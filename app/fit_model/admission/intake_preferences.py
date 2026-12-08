"""Source-backed task preferences and explicitly reviewed worker traits."""
import re

from ..matching.languages import normalize_language, split_requirements
from ..planner.scheduling import require


TRAIT_OPTIONS = {
    'SMOKING': {'NON_SMOKER', 'SMOKER'},
    'GENDER': {'FEMALE', 'MALE'},
    'INTERACTION_STYLE': {'QUIET', 'TALKATIVE'},
}
HARD_CONDITION = re.compile(r'(?<!不)必须|一定要|务必|属于准入条件|必需的|必要条件|都得满足')
CLAUSE = re.compile(r'[^，。；！？\n]+')
HARD_LANGUAGE_CLAUSE = re.compile(r'(?:(?:护工|护理员|工作人员)\s*)?(?:必须|一定要|务必)\s*(?:会说|会讲|会)\s*(.+)')
SOFT_PERSON = re.compile(
    r'(?P<name>[\u4e00-\u9fff](?:阿姨|师傅|老师|先生|女士))'
    r'(?:优先(?:考虑|联系)?|(?:列在|排在)候选首位|(?:是|作为)首选)'
)


# 整理审核确认的护工特征。供 _approve_worker 调用。
def reviewed_traits(payload, now, until, ref, evidence):
    choices = payload.get('verified_traits', {})
    require(isinstance(choices, dict), '已核实人员特征格式不正确')
    require(not choices or payload.get('traits_verified') is True, '请确认所选人员特征已核实，不能仅依据自述推断')
    result = {}
    for dimension, value in choices.items():
        require(dimension in TRAIT_OPTIONS and isinstance(value, str) and value in TRAIT_OPTIONS[dimension], '人员特征选项不支持')
        result[dimension] = evidence(now, until, ref, values=[value], complete=True)
    return result


# 校验表单中的偏好和必要条件选项。供 reviewed_preferences、field_value 调用。
def task_preferences(choices):
    require(isinstance(choices, list) and len(choices) <= len(TRAIT_OPTIONS), '偏好或必要条件格式不正确')
    result, seen = [], set()
    for choice in choices:
        require(isinstance(choice, dict), '偏好或必要条件格式不正确')
        dimension, target, kind = (choice.get(key) for key in ('dimension_id', 'target', 'kind'))
        require(isinstance(dimension, str) and dimension in TRAIT_OPTIONS and dimension not in seen, '偏好维度无效或重复')
        require(isinstance(target, str) and target in TRAIT_OPTIONS[dimension], '偏好选项不支持')
        require(kind in ('SOFT', 'HARD'), '请选择优先考虑或必须满足')
        seen.add(dimension)
        result.append(dict(dimension_id=dimension, target=target, kind=kind))
    return result


# 将审核确认的需求条件拆为软偏好与硬要求。供 _apply_service_change、_approve_task 调用。
def reviewed_preferences(payload, task, now, until, ref, evidence):
    choices = task_preferences(payload.get('verified_preferences', []))
    require(not choices or payload.get('preferences_verified') is True, '请与老人或有效代理核实偏好及必要条件')
    soft, hard = [], []
    for choice in choices:
        dimension, target, kind = (choice[key] for key in ('dimension_id', 'target', 'kind'))
        record = evidence(now, until, ref, task_id=task['task_id'], plan_version=task['plan_version'], role_id='care',
                          dimension_id=dimension, targets=[target], operator='ANY', kind=kind,
                          source='SELF' if task['expression']['value']=='CAN_EXPRESS' else 'PROXY')
        (hard if kind=='HARD' else soft).append(record)
    return soft, hard


# 从有来源的提取结果整理偏好并保留待确认项。供 task_form_options、compile_task 调用。
def automatic_preferences(record):
    """Use source-backed structured extraction; ambiguous requirements stay visible."""
    origin = record.get('agent_origin') or {}
    messages = {m['message_id']: m['text'] for m in origin.get('messages', [])}
    groups, pending = {}, []
    hard_excerpts = {}
    named_excerpts = {}
    for requirement in origin.get('requirements', []):
        source = requirement.get('source', {})
        dimension, target = requirement.get('dimension_id'), requirement.get('target')
        excerpt = source.get('excerpt')
        message_id = source.get('message_id')
        if (requirement.get('kind')=='HARD' and isinstance(excerpt,str) and excerpt
                and excerpt in messages.get(message_id,'')):
            hard_excerpts.setdefault(message_id,set()).add(excerpt.strip(' ，。；！？\n'))
        if (requirement.get('category')=='PREFERENCE' and not dimension and isinstance(excerpt,str)
                and excerpt in messages.get(message_id,'')):
            named_excerpts.setdefault(message_id,[]).append(excerpt)
        supported = (requirement.get('category') == 'PREFERENCE' and
                     isinstance(dimension, str) and dimension in TRAIT_OPTIONS and
                     isinstance(target, str) and target in TRAIT_OPTIONS[dimension] and
                     requirement.get('kind') in ('SOFT', 'HARD') and
                     isinstance(excerpt, str) and bool(excerpt) and
                     excerpt in messages.get(source.get('message_id'), ''))
        if supported:
            groups.setdefault(dimension, []).append(requirement)
        else:
            pending.append(requirement)
    for message in origin.get('messages', []):
        if message.get('role','USER')!='USER' or message.get('input_kind') in ('FORM_EDIT','EXPLICIT_SUBMIT'):
            continue
        message_id = message['message_id']
        for clause in CLAUSE.findall(message['text']):
            excerpt = clause.strip()
            if HARD_CONDITION.search(excerpt) and excerpt not in hard_excerpts.get(message_id,()):
                pending.append(dict(category='SERVICE_NOTE',kind='HARD',value=excerpt,evidence_status='UNVERIFIED',
                    source=dict(kind='USER_INPUT',message_id=message_id,excerpt=excerpt)))
            person = SOFT_PERSON.fullmatch(excerpt)
            if person and message['text'].count(person['name'])==1 and not any(
                    person['name'] in quoted for quoted in named_excerpts.get(message_id,())):
                pending.append(dict(category='PREFERENCE',kind='SOFT',value=excerpt,evidence_status='UNVERIFIED',
                    source=dict(kind='USER_INPUT',message_id=message_id,excerpt=excerpt)))
    choices = []
    for dimension, requirements in groups.items():
        if len({(r['target'], r['kind']) for r in requirements}) != 1:
            pending.extend(requirements)
            continue
        r = requirements[-1]
        choices.append(dict(dimension_id=dimension, target=r['target'], kind=r['kind'], source=r['source']))
    return dict(choices=choices, pending=pending)


# 合并表单与旧申请的提取结果得到审核选项。供 compile_task、_run_agent_model 调用。
def task_form_options(record, automatic=None):
    """Use submitted form values, with extraction as a fallback for older applications and drafts."""
    if automatic is None:
        automatic = automatic_preferences(record)
    data = record['data']
    languages, qualifications, unresolved = [], [], []
    for requirement in automatic['pending']:
        category, kind = requirement['category'], requirement['kind']
        if category in ('LANGUAGE', 'QUALIFICATION') and kind == 'HARD' and requirement.get('normalized_value'):
            (languages if category == 'LANGUAGE' else qualifications).append(requirement['normalized_value'])
        elif kind in ('HARD', 'UNSPECIFIED'):
            unresolved.append(requirement['value'])
    qualifications, languages = split_requirements(data.get('professional_requirements', qualifications),
                                                   data.get('language_requirements', languages))
    quoted = {item.get('source', {}).get('excerpt', '').strip(' ，。；！？\n')
              for item in (*automatic['pending'], *automatic['choices'])}
    for clause in (item.strip() for item in CLAUSE.findall(data.get('notes', ''))):
        match = HARD_LANGUAGE_CLAUSE.fullmatch(clause)
        if (HARD_CONDITION.search(clause) and clause not in quoted and
                not (match and normalize_language(match[1]) in languages)):
            unresolved.append(clause)
    options = dict(language_requirements=languages, professional_requirements=qualifications,
                   preferences=data.get('preferences', automatic['choices']))
    origin_fields = (record.get('agent_origin') or {}).get('fields', {})
    count = data.get('worker_count', origin_fields.get('worker_count'))
    if count is not None:
        options['worker_count'] = count
    return options, list(dict.fromkeys(unresolved))
