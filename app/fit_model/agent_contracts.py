"""Candidate validation and deterministic readiness. Model text is never an execution result."""
from datetime import timedelta, timezone
import re
from .engine import timestamp
from .workflow_contracts import WorkflowError
from .intake import SERVICE_TYPES

LOCAL = timezone(timedelta(hours=8))
FIELD_LABELS = dict(service_type='服务类型', items='具体服务内容', start='最早开始时间',
                    latest_start='最晚开始时间', end='最晚结束时间', duration_minutes='服务时长',
                    location='服务地址', contact_name='联系人', phone='联系电话', notes='本次提示', worker_count='同时服务人数')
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
SHOPPING_COMPANIONSHIP = re.compile(r'陪(?:同|伴|着|我|她|他)(?:老人)?(?:去)?买菜|买菜陪伴|一起买菜')
DATE_REFERENCE = r'(?:今天|今日|明天|明日|后天|下一天|次日|(?:\d{4}年\s*)?\d{1,2}月\d{1,2}[日号])'
DATE_REFERENCES = re.compile(DATE_REFERENCE)
DATE_CLAUSE_SEPARATOR = re.compile(r'[，。；！？,;\n]')
DATE_CORRECTION = re.compile(
    rf'(?:不要|取消|作废)(?:刚才说的|刚才的|原定的|原来的)?\s*{DATE_REFERENCE}'
    rf'(?=$|[，。！？、；\s]|的?(?:服务|预约|安排|需求|记录|时段|时间|上午|下午))|'
    rf'{DATE_REFERENCE}{WITHDRAWN_WINDOW_EXPRESSION}|'
    rf'(?:改成|改为|改到|改至)\s*{DATE_REFERENCE}'
)


def followup_question(fields, issues):
    if issues:
        return ' '.join(issues[:2])
    if not fields.get('service_type') or not fields.get('items'):
        return '您希望工作人员具体帮您做些什么？'
    if not fields.get('start'):
        return '您希望哪一天、几点开始？如果时间灵活，也可以告诉我从几点到几点方便安排。'
    if not fields.get('duration_minutes'):
        return '这次服务大约需要多长时间？'
    if not fields.get('end') and not fields.get('latest_start'):
        return '您最晚几点可以开始，或者需要几点前结束？如果必须按刚才的时间开始，可以直接说“就这个时间开始”。'
    for field, question in [('location', '这次服务的详细地址在哪里？'),
                            ('contact_name', '这次服务联系谁比较方便？'),
                            ('phone', '请问联系人的电话号码是多少？')]:
        if not fields.get(field):
            return question
    return '需求草稿已完整。请核对后由您明确提交，提交后仍需站点审核。'


def fail(message, code='AGENT_INPUT', status=422):
    raise WorkflowError(code, message, status)


class ExtractionFieldError(WorkflowError):
    """Expose only a known field name and a fixed rejection reason for diagnostics."""

    def __init__(self, code, detail, field, reason):
        super().__init__(code, detail, 422)
        self.rejection = dict(field=field if field in FIELD_LABELS or field in ('requirements','clarifications')
                              else 'UNKNOWN', reason=reason)


def service_type_from_items(items, excerpt, message_text):
    """Return a category only if every explicit item is present and maps to the same type."""
    if '陪同散步' in items and WALK_ASSISTANCE.search(message_text):
        return None
    if '买菜' in items and SHOPPING_COMPANIONSHIP.search(message_text):
        return None
    categories = {EXPLICIT_ITEM_SERVICE_TYPES.get(item) if item in excerpt else None for item in items}
    return next(iter(categories)) if len(categories)==1 else None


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


def readiness(fields, now, clarifications=()):
    fields=dict(fields)
    if fields.get('start') and fields.get('end') and not fields.get('duration_minutes') and not fields.get('latest_start'):
        minutes=(timestamp(fields['end'])-timestamp(fields['start'])).total_seconds()/60
        if minutes.is_integer() and 15<=minutes<=1440:fields['duration_minutes']=int(minutes)
    if fields.get('start') and fields.get('duration_minutes') and not fields.get('end') and not fields.get('latest_start'):
        fields['end']=(timestamp(fields['start'])+timedelta(minutes=fields['duration_minutes'])).isoformat()
    missing = [FIELD_LABELS[k] for k in REQUIRED if not fields.get(k)]
    issues = []
    if not fields.get('end') and not fields.get('latest_start'):
        missing.append('最晚开始时间或最晚结束时间')
    for question in clarifications:
        if question not in issues:
            issues.append(question)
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
    return dict(ready=not missing and not issues, missing=missing, issues=issues,
                intake_start=start, intake_end=effective_end, duration_minutes=duration,
                question=followup_question(fields, issues))


def validate_extraction(result, messages, resolve_source=None):
    if not isinstance(result, dict) or set(result) - {'fields', 'requirements', 'clarifications'}:
        fail('模型返回了未开放的内容，草稿已保留，请手动核对。', 'AGENT_MODEL_OUTPUT')
    fields, requirements, questions = (result.get(k, []) for k in ('fields', 'requirements', 'clarifications'))
    if (not isinstance(fields, list) or len(fields) > 20 or not isinstance(requirements, list) or
            len(requirements) > 30 or not isinstance(questions, list) or len(questions) > 5):
        fail('模型输出格式不正确，草稿已保留。', 'AGENT_MODEL_OUTPUT')
    sources = {m['message_id']: m for m in messages if m['role'] == 'USER'}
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
        return dict(message_id=message['message_id'], excerpt=excerpt, kind='MODEL_CANDIDATE')
    patches, seen = [], set()
    for record in fields:
        if not isinstance(record, dict) or set(record) != {'field', 'value', 'message_id', 'excerpt'}:
            fail('模型字段格式不正确。', 'AGENT_MODEL_OUTPUT')
        key = record['field']
        if not isinstance(key, str) or key in seen:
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
            if DAY_PART.search(excerpt) and not CLOCK_TIME.search(excerpt) and '几点' not in excerpt:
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
        from .intake_preferences import TRAIT_OPTIONS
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
