"""Candidate validation and deterministic readiness. Model text is never an execution result."""
from datetime import timedelta, timezone
import re
from ..matching.engine import timestamp
from ..matching.care_skills import reviewed_service_type, walking_clarifications, walking_languages
from ..core.workflow_contracts import WorkflowError
from ..admission.intake import SERVICE_TYPES, lines
from ..admission.intake_preferences import task_form_options, task_preferences

LOCAL = timezone(timedelta(hours=8))
FIELD_LABELS = dict(service_type='服务类型', items='具体服务内容', start='最早开始时间',
                    latest_start='最晚开始时间', end='最晚结束时间', duration_minutes='服务时长',
                    location='服务地址', contact_name='联系人', phone='联系电话', notes='本次提示', worker_count='同时服务人数',
                    language_requirements='必须会的沟通语言', professional_requirements='必须具备的资格', preferences='护工偏好')
OPTIONAL_TASK_FIELDS = ('worker_count', 'language_requirements', 'professional_requirements', 'preferences')
REQUIRED = ('service_type', 'items', 'start', 'duration_minutes', 'location', 'contact_name', 'phone')
LIMITS = dict(location=300, contact_name=80, phone=40, notes=2000)
RELATIVE_DAYS = {'今天': 0, '今日': 0, '明天': 1, '明日': 1, '下一天': 1, '次日': 1, '后天': 2}
DAY_PART = re.compile(r'早上|上午|中午|下午|晚上')
CLOCK_EXPRESSION = r'(?:\d{1,2}[:：]\d{2}|[\d零一二两三四五六七八九十]+点(?:半|[\d零一二两三四五六七八九十]+分)?)'
CLOCK_TIME = re.compile(CLOCK_EXPRESSION)
WITHDRAWN_DATE = re.compile(r'(?<!不)(?:不要|取消|作废)(?:刚才说的|刚才的|原定的|原来的)?\s*$')
WITHDRAWN_TIME = (rf'\s*(?:{DAY_PART.pattern})?\s*{CLOCK_EXPRESSION}'
                  rf'(?:\s*(?:到|至|[-—～])\s*(?:{DAY_PART.pattern})?\s*{CLOCK_EXPRESSION})?')
WITHDRAWN_WINDOW_EXPRESSION = (rf'(?:的)?(?:{WITHDRAWN_TIME})?'
                               r'(?:原|服务|预约|申请|安排|需求|记录|时段|时间){0,3}\s*(?:作废|取消|不安排|不做了|不要了)')
WITHDRAWN_WINDOW = re.compile('^'+WITHDRAWN_WINDOW_EXPRESSION)
SCHEDULE_FIELDS = ('start', 'latest_start', 'end')
EXPLICIT_ITEM_SERVICE_TYPES_V1 = {
    '协助如厕':'LIFE_CARE', '协助翻身':'LIFE_CARE', '做饭':'LIFE_CARE',
    '协助进餐':'LIFE_CARE', '喂饭':'LIFE_CARE', '助浴':'LIFE_CARE', '协助洗澡':'LIFE_CARE',
    '穿衣':'LIFE_CARE', '协助穿衣':'LIFE_CARE',
    '聊天':'COMPANIONSHIP', '聊天陪伴':'COMPANIONSHIP', '陪同聊天':'COMPANIONSHIP', '陪伴聊天':'COMPANIONSHIP',
    '陪同散步':'COMPANIONSHIP',
    '室内行走协助':'MOBILITY_ASSISTANCE', '协助行走':'MOBILITY_ASSISTANCE',
    '协助移动':'MOBILITY_ASSISTANCE', '协助起床':'MOBILITY_ASSISTANCE',
}
EXPLICIT_ITEM_SERVICE_TYPES_V2 = {**EXPLICIT_ITEM_SERVICE_TYPES_V1,'买菜':'LIFE_CARE'}
EXPLICIT_ITEM_SERVICE_TYPES = EXPLICIT_ITEM_SERVICE_TYPES_V2
WALK_ASSISTANCE = re.compile(r'搀扶|扶着|扶一把|扶[我她他]|扶助|行动协助|行走协助|协助行走|移动协助|助行')
WALK_COMPANIONSHIP = re.compile(r'一起(?:去)?散步|陪(?:同|伴|着|我|他|她)(?:去)?散步')
SHOPPING_COMPANIONSHIP = re.compile(r'陪(?:同|伴|着|我|她|他)(?:老人)?(?:去)?买菜|买菜陪伴|一起买菜')
DATE_REFERENCE = r'(?:今天|今日|明天|明日|后天|下一天|次日|(?:\d{4}年\s*)?\d{1,2}月\d{1,2}[日号])'
DATE_REFERENCES = re.compile(DATE_REFERENCE)
DATE_WITH_PART = re.compile(rf'({DATE_REFERENCE})\s*({DAY_PART.pattern})')
ASK_START = '您希望具体几点开始？如果时间灵活，也可以告诉我从几点到几点方便安排。还没说日期的话，请一起告诉我。'
DATE_CLAUSE_SEPARATOR = re.compile(r'[，。；！？,;\n]')
DATE_CORRECTION = re.compile(
    rf'(?:不要|取消|作废)(?:刚才说的|刚才的|原定的|原来的)?\s*{DATE_REFERENCE}'
    rf'(?=$|[，。！？、；\s]|的?(?:服务|预约|安排|需求|记录|时段|时间|上午|下午))|'
    rf'{DATE_REFERENCE}{WITHDRAWN_WINDOW_EXPRESSION}|'
    rf'(?:改成|改为|改到|改至)\s*{DATE_REFERENCE}'
)


# 选择收集缺失需求信息时使用的追问。供 readiness 调用。
def followup_question(fields, issues):
    if issues:
        return ' '.join(issues[:2])
    if not fields.get('items'):
        return '您希望工作人员具体帮您做些什么？'
    if not fields.get('start'):
        return ASK_START
    if not fields.get('duration_minutes'):
        return '这次服务大约需要多长时间？'
    if not fields.get('end') and not fields.get('latest_start'):
        return '您最晚几点可以开始，或者需要几点前结束？如果必须按刚才的时间开始，可以直接说“就这个时间开始”。'
    if not fields.get('service_type'):
        return '您希望工作人员陪伴、协助行动，还是帮忙做生活照护？'
    for field, question in [('location', '这次服务的详细地址在哪里？'),
                            ('contact_name', '这次服务联系谁比较方便？'),
                            ('phone', '请问联系人的电话号码是多少？')]:
        if not fields.get(field):
            return question
    return '需求草稿已完整。请核对后由您明确提交，提交后仍需站点审核。'


# 以提取结果无效为由中止校验。供 validate_service_review、field_value 调用。
def fail(message, code='AGENT_INPUT', status=422):
    raise WorkflowError(code, message, status)


class ExtractionFieldError(WorkflowError):
    """Expose only a known field name and a fixed rejection reason for diagnostics."""

    # 保存提取字段校验错误信息。创建 ExtractionFieldError 实例时调用。
    def __init__(self, code, detail, field, reason):
        super().__init__(code, detail, 422)
        self.rejection = dict(field=field if field in FIELD_LABELS or field in ('requirements','clarifications')
                              else 'UNKNOWN', reason=reason)


# 根据具体护理项目归纳服务类别。供 _run_agent_model 调用。
def service_type_from_items(items, excerpt, message_text):
    """Return a category only if every explicit item is present and maps to the same type."""
    if all(item in excerpt for item in items):
        walking_category = reviewed_service_type(items, None)
        if walking_category == 'MOBILITY_ASSISTANCE':
            return walking_category
        if (walking_category == 'COMPANIONSHIP' and (items != ['散步'] or WALK_COMPANIONSHIP.search(message_text))
                and not WALK_ASSISTANCE.search(message_text)):
            return walking_category
    walk_items = {'散步', '陪伴散步', '陪同散步'}.intersection(items)
    if walk_items and (WALK_ASSISTANCE.search(message_text) or
                       ('散步' in walk_items and not WALK_COMPANIONSHIP.search(message_text))):
        return None
    if '买菜' in items and SHOPPING_COMPANIONSHIP.search(message_text):
        return None
    categories = {('COMPANIONSHIP' if item in walk_items else EXPLICIT_ITEM_SERVICE_TYPES.get(item))
                  if item in excerpt else None for item in items}
    return next(iter(categories)) if len(categories)==1 else None


# 校验模型复核的各项服务及其原文依据。供 _run_agent_model 调用。
def validate_service_review(result, messages, missing):
    """Only accept the requested fields. A recovered item is the quoted text itself."""
    if (not isinstance(result, dict) or set(result) - {'fields', 'requirements', 'clarifications'} or
            result.get('requirements', []) != [] or result.get('clarifications', []) != [] or
            not isinstance(result.get('fields'), list) or len(result['fields']) > 31):
        fail('缺项复核格式不正确。', 'AGENT_MODEL_OUTPUT')
    items, additions, type_seen = {}, [], False
    for field in result['fields']:
        if not isinstance(field, dict) or field.get('field') not in missing:
            fail('缺项复核返回了无关字段。', 'AGENT_MODEL_OUTPUT')
        if field['field'] == 'items':
            if set(field) != {'field', 'message_id', 'excerpt'}:
                fail('补录项目须直接引用原话。', 'AGENT_MODEL_OUTPUT')
            patch, _, _ = validate_extraction({'fields': [dict(field, value=[field['excerpt']])]}, messages)
            _, values, source = patch[0]
            items.setdefault(values[0], source)
        else:
            if type_seen:
                fail('缺项复核返回了重复的服务类别。', 'AGENT_MODEL_OUTPUT')
            type_seen = True
            patch, _, _ = validate_extraction({'fields': [field]}, messages)
            if patch[0][1]:
                additions.extend(patch)
    if items:
        if len(items) > 30:
            fail('请按项核对服务内容。', 'AGENT_MODEL_OUTPUT')
        sources = list(items.values())
        source = dict(sources[0], kind='MODEL_SERVICE_REVIEW', item_sources=sources)
        additions.append(('items', list(items), source))
    return additions


# 提取用于解释日期的上下文。供 agent_form_state、validate_extraction 调用。
def _active_dates(excerpt):
    dates = set()
    withdrawn = False
    for clause in DATE_CLAUSE_SEPARATOR.split(excerpt):
        for match in DATE_REFERENCES.finditer(clause):
            if (WITHDRAWN_DATE.search(clause[:match.start()]) or
                    WITHDRAWN_WINDOW.match(clause[match.end():])):
                withdrawn = True
            else:
                dates.add(match.group())
    return dates, withdrawn


# 取出需求字段承载的值。供 validate_extraction、apply_hypothesis 调用。
def field_value(field, value):
    if field not in FIELD_LABELS:
        fail('包含未开放的需求字段。')
    if value is None:
        return None
    if field == 'service_type':
        if not isinstance(value, str) or value not in SERVICE_TYPES:
            fail('请选择现有服务类型；其他需求请联系站点核实。')
    elif field == 'worker_count':
        if type(value) is not int or not 1 <= value <= 5:
            fail('同时服务人数须为一到五人。')
    elif field == 'duration_minutes':
        if type(value) is not int or not 15 <= value <= 1440:
            fail('服务时长须为十五至一千四百四十分钟的整数。')
    elif field == 'items':
        if (not isinstance(value, list) or not 1 <= len(value) <= 30 or
                any(not isinstance(v, str) or not v.strip() or len(v) > 300 for v in value)):
            fail('请填写具体服务项目，每项不超过三百字。')
        value = list(dict.fromkeys(v.strip() for v in value))
    elif field in ('language_requirements', 'professional_requirements'):
        value = lines({field: value}, field, True)
    elif field == 'preferences':
        value = task_preferences(value)
    elif field in ('start', 'latest_start', 'end'):
        if not isinstance(value, str) or len(value) > 50:
            fail('请填写完整日期、时间和时区。')
        try:
            value = timestamp(value).astimezone(LOCAL).isoformat()
        except (ValueError, TypeError):
            fail('请填写完整日期、时间和时区。')
    else:
        if not isinstance(value, str) or len(value) > LIMITS[field]:
            fail('需求字段过长或格式不正确。')
        value = value.strip()
    return value


# 判断需求是否具备提交条件并列出缺项。供 agent_form_state、compile_task 调用。
def readiness(fields, now, clarifications=(), *, default_window_multiplier=1):
    fields=dict(fields)
    if fields.get('start') and fields.get('end') and not fields.get('duration_minutes') and not fields.get('latest_start'):
        minutes=(timestamp(fields['end'])-timestamp(fields['start'])).total_seconds()/60
        if minutes.is_integer() and 15<=minutes<=1440:fields['duration_minutes']=int(minutes)
    if fields.get('start') and fields.get('duration_minutes') and not fields.get('end') and not fields.get('latest_start'):
        fields['end'] = (timestamp(fields['start']) +
                         timedelta(minutes=default_window_multiplier * fields['duration_minutes'])).isoformat()
    missing = [FIELD_LABELS[k] for k in REQUIRED if not fields.get(k)]
    issues = []
    if not fields.get('end') and not fields.get('latest_start'):
        missing.append('最晚开始时间或最晚结束时间')
    start, end, duration = fields.get('start'), fields.get('end'), fields.get('duration_minutes')
    latest = fields.get('latest_start')
    effective_end = None
    if start:
        if timestamp(start) <= timestamp(now):
            issues.append('服务时间已经到期，请填写新的实际可接受时间。')
        if latest and timestamp(latest) < timestamp(start):
            issues.append('最晚开始时间不能早于最早开始时间。')
        ends = [timestamp(end)] if end else []
        if latest and duration:
            ends.append(timestamp(latest) + timedelta(minutes=duration))
        if ends:
            effective_end = min(ends).astimezone(LOCAL).isoformat()
            if duration and (timestamp(effective_end)-timestamp(start)).total_seconds() < duration*60:
                issues.append('当前时间范围容纳不下完整服务，请核对开始、结束和时长。')
    question = followup_question(fields, issues or ([] if missing else clarifications))
    issues = list(dict.fromkeys([*issues, *clarifications]))
    return dict(ready=not missing and not issues, missing=missing, issues=issues,
                intake_start=start, intake_end=effective_end, duration_minutes=duration,
                question=question)


# 把当前需求字段整理成可编辑表单状态。供 agent_session_state、_run_agent_model 调用。
def agent_form_state(session, messages, now):
    origin = dict(requirements=session['requirements'], messages=session.get('inherited_messages', []) + messages)
    options, unresolved = task_form_options(dict(data=session['fields'], agent_origin=origin))
    items = session['fields'].get('items', [])
    options['language_requirements'] = list(dict.fromkeys(options['language_requirements'] + walking_languages(items)))
    options['preferences'] = task_preferences(options['preferences'])
    fields = dict(session['fields'], **options)
    editable = session['status'] not in ('SUBMITTED', 'WITHDRAWN')
    ready = readiness(fields, now, session.get('clarifications', []) if unresolved else [],
                      default_window_multiplier=2 if editable else 1)
    if (editable and ready['intake_end'] and timestamp(ready['intake_start']) > timestamp(now)
            and not (fields.get('end') or fields.get('latest_start'))):
        start = timestamp(ready['intake_start']).astimezone(LOCAL)
        end = timestamp(ready['intake_end']).astimezone(LOCAL)
        end_day = '' if end.date() == start.date() else f'{end.month}月{end.day}日 '
        ready['default_end_summary'] = (f'草稿最早开始时间为{start.month}月{start.day}日 {start:%H:%M}，'
                                        f'服务时长{ready["duration_minutes"]}分钟，'
                                        f'系统暂填最晚结束时间为{end_day}{end:%H:%M}。')
    if questions := walking_clarifications(items, fields.get('service_type')):
        ready.update(ready=False, question=questions[0], issues=[*ready['issues'], *questions])
    if ready['question'] == ASK_START:
        latest = next((message for message in reversed(messages) if message['role']=='USER' and
                       not message.get('input_kind') and DATE_REFERENCES.search(message['text'])), None)
        if latest:
            dates, withdrawn = _active_dates(latest['text'])
            period = DATE_WITH_PART.search(latest['text'])
            same_day = timestamp(latest['sent_at']).astimezone(LOCAL).date() == timestamp(now).astimezone(LOCAL).date()
            if not withdrawn and len(dates) == 1 and period and period[1] in dates and same_day:
                question = f'您{period[1]}{period[2]}具体几点方便开始？'
                if not fields.get('duration_minutes') and not fields.get('end'):
                    question += '这次大约需要多长时间？'
                ready['question'] = question
    if (recall := session.get('history_recall')) and recall.get('question'):
        ready.update(ready=False, question=recall['question'], issues=[*ready['issues'], recall['question']])
    return fields, ready


# 校验模型返回的字段、取值和原文依据。供 validate_service_review、_run_agent_model 调用。
def validate_extraction(result, messages, resolve_source=None):
    if not isinstance(result, dict) or set(result) - {'fields', 'requirements', 'clarifications'}:
        fail('模型返回了未开放的内容，草稿已保留，请手动核对。', 'AGENT_MODEL_OUTPUT')
    fields, requirements, questions = (result.get(k, []) for k in ('fields', 'requirements', 'clarifications'))
    if (not isinstance(fields, list) or len(fields) > 20 or not isinstance(requirements, list) or
            len(requirements) > 30 or not isinstance(questions, list) or len(questions) > 5):
        fail('模型输出格式不正确，草稿已保留。', 'AGENT_MODEL_OUTPUT')
    sources = {m['message_id']: m for m in messages if m['role'] == 'USER'}
    # 核对候选字段引用的消息及原文位置。供 validate_extraction 调用。
    def source(record, field):
        message_id = record.get('message_id')
        message = sources.get(message_id) if isinstance(message_id, str) else None
        excerpt = record.get('excerpt')
        if (not message or not isinstance(excerpt, str) or not 0 < len(excerpt) <= 1000 or
                excerpt not in message['text']):
            raise ExtractionFieldError('AGENT_MODEL_OUTPUT', '模型字段缺少可核对的原话来源，草稿已保留。',
                                       field, 'SOURCE_NOT_FOUND')
        if resolve_source:
            try:
                return resolve_source(message_id, excerpt)
            except ValueError:
                raise ExtractionFieldError('AGENT_MODEL_OUTPUT', '模型引用无法对应原话，草稿已保留。',
                                           field, 'SOURCE_MAPPING_INVALID') from None
        start = message['text'].find(excerpt)
        return dict(kind='MODEL_CANDIDATE', message_id=message_id, excerpt=excerpt,
                    sent_at=message.get('sent_at'), start=start, end=start + len(excerpt))
    patches, seen = [], set()
    for record in fields:
        if not isinstance(record, dict) or set(record) != {'field', 'value', 'message_id', 'excerpt'}:
            fail('模型字段格式不正确。', 'AGENT_MODEL_OUTPUT')
        key = record['field']
        if not isinstance(key, str) or key in seen or (key in OPTIONAL_TASK_FIELDS and key != 'worker_count'):
            fail('模型字段重复或无效。', 'AGENT_MODEL_OUTPUT')
        seen.add(key)
        try:
            value = field_value(key, record['value'])
        except WorkflowError as error:
            raise ExtractionFieldError(error.code, error.detail, key, 'INVALID_VALUE') from None
        provenance = source(record,key)
        if value is not None and key in SCHEDULE_FIELDS and provenance.get('sent_at'):
            excerpt = provenance['excerpt']
            dates, withdrawn = _active_dates(excerpt)
            # A short quote from a cancelled clause cannot make the old time usable.
            quoted = record['excerpt']
            message_text = sources[record['message_id']]['text']
            clauses = [clause for clause in DATE_CLAUSE_SEPARATOR.split(message_text) if quoted in clause]
            if len(clauses) == 1 and clauses[0] != quoted:
                clause_dates, clause_withdrawn = _active_dates(clauses[0])
                if clause_withdrawn and not clause_dates:
                    dates, withdrawn = clause_dates, clause_withdrawn
            if withdrawn and not dates:
                raise ExtractionFieldError('AGENT_MODEL_OUTPUT', '请用更正后的服务日期和时间核对需求。',
                                           key, 'WITHDRAWN_DATE_SOURCE')
            offsets = {RELATIVE_DAYS.get(date) for date in dates}
            if len(offsets) == 1 and None not in offsets:
                source_day = timestamp(provenance['sent_at']).astimezone(LOCAL).date()
                if timestamp(value).date() != source_day + timedelta(days=next(iter(offsets))):
                    raise ExtractionFieldError('AGENT_MODEL_OUTPUT', '模型日期与原话发送日期不符，请核对服务时间。',
                                               key, 'RELATIVE_DATE_MISMATCH')
            if DAY_PART.search(excerpt) and not CLOCK_TIME.search(excerpt):
                raise ExtractionFieldError('AGENT_MODEL_OUTPUT', '仅有上午或下午时不能推定具体钟点，请补充可服务时段。',
                                           key, 'CLOCK_NOT_EXPLICIT')
        patches.append((key, value, provenance))
    clean_requirements = []
    for record in requirements:
        if (not isinstance(record, dict) or set(record) - {'category', 'kind', 'value', 'message_id', 'excerpt', 'dimension_id', 'target', 'normalized_value'} or
                record.get('category') not in ('LANGUAGE', 'QUALIFICATION', 'PREFERENCE', 'SERVICE_NOTE') or
                record.get('kind') not in ('HARD', 'SOFT', 'UNSPECIFIED') or
                not isinstance(record.get('value'), str) or not 0 < len(record['value'].strip()) <= 1000):
            raise ExtractionFieldError('AGENT_MODEL_OUTPUT', '模型条件格式不正确。', 'requirements',
                                       'REQUIREMENT_SHAPE_INVALID')
        from ..admission.intake_preferences import TRAIT_OPTIONS
        mapping = {}
        if 'dimension_id' in record or 'target' in record:
            dimension, target = record.get('dimension_id'), record.get('target')
            if (record['category'] != 'PREFERENCE' or not isinstance(dimension, str) or
                    dimension not in TRAIT_OPTIONS or not isinstance(target, str) or target not in TRAIT_OPTIONS[dimension]):
                raise ExtractionFieldError('AGENT_MODEL_OUTPUT', '模型匹配条件格式不正确。', 'requirements',
                                           'REQUIREMENT_TARGET_INVALID')
            mapping = dict(dimension_id=dimension, target=target)
        if 'normalized_value' in record:
            normalized=record['normalized_value']
            if record['category'] not in ('LANGUAGE','QUALIFICATION') or not isinstance(normalized,str) or not normalized.strip() or len(normalized)>120:
                raise ExtractionFieldError('AGENT_MODEL_OUTPUT', '模型条件名称格式不正确。', 'requirements',
                                           'REQUIREMENT_NORMALIZED_VALUE_INVALID')
            mapping['normalized_value']=normalized.strip()
        clean_requirements.append(dict(category=record['category'], kind=record['kind'],
                                       value=record['value'].strip(), source=source(record,'requirements'),
                                       evidence_status='UNVERIFIED', **mapping))
    if any(not isinstance(q, str) or not q.strip() or len(q) > 300 for q in questions):
        raise ExtractionFieldError('AGENT_MODEL_OUTPUT', '模型澄清项格式不正确。', 'clarifications',
                                   'CLARIFICATION_SHAPE_INVALID')
    return patches, clean_requirements, [q.strip() for q in questions]
