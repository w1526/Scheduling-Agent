"""Service items used to match reviewed, task-independent care skills."""

from hashlib import sha256
import re
import unicodedata
from .languages import basic_language


SKILL_GROUPS = {
    'DAILY': ('协助进食', '协助饮水', '协助穿脱衣', '协助洗漱'),
    'COMPANION': ('聊天陪伴',),
}
INDIVIDUAL_SKILLS = ('搀扶行走', '床椅转移', '协助起身', '协助翻身', '协助如厕', '助浴', '陪同外出')
SKILLS = frozenset(INDIVIDUAL_SKILLS).union(*SKILL_GROUPS.values())

ALIASES = {
    '协助进食': ('协助进餐', '协助用餐', '协助吃饭', '帮忙吃饭', '帮老人吃饭', '帮他吃饭', '喂饭'),
    '协助饮水': ('协助进水', '协助喝水', '喂水'),
    '协助穿脱衣': ('协助穿衣', '协助脱衣', '协助更衣', '穿衣'),
    '协助洗漱': ('洗漱', '协助洗脸', '协助刷牙'),
    '聊天陪伴': ('聊天', '陪聊天', '陪伴聊天', '陪同聊天', '陪老人聊天'),
    '搀扶行走': ('搀扶', '协助行走', '室内行走协助', '搀扶走路', '扶老人走到餐桌'),
    '床椅转移': ('床到轮椅转移', '轮椅转移', '从床转移到轮椅', '协助从床转移到轮椅', '协助转移到轮椅'),
    '协助起身': ('协助起床', '扶起身'),
    '助浴': ('协助洗澡', '上门助浴'),
    '陪同外出': ('陪同散步', '陪伴散步', '散步'),
}
SKILL_PREFIX = 'CARE_SKILL/'
CUSTOM_PREFIX = 'CARE_ITEM/'
ORDINARY_WALK = 'CARE_SERVICE/普通陪伴'
WALK_SKILL = SKILL_PREFIX + '搀扶行走'
WALK_CLARIFICATION = '您需要有人陪着走，还是需要对方扶着您？'

_WALK = re.compile(
    r'(?:请|想请)?(?:有人|找个人)?(?:陪(?:同|伴|着?(?:我|他|她|老人))|(?:跟我)?一起)?'
    r'(?:去)?(?:出门|下楼|出去|到楼下|在楼下|在小区(?:里)?|到小区(?:里)?|在公园(?:里)?|去公园)?'
    r'(?:散散步|散步|走走|走一走|溜达(?:一圈)?|遛弯(?:儿)?)')
_WALK_ASSISTANCE = re.compile(
    r'(?:过(?:台阶|马路)时|走路时)?(?:请|要|需要)?(?:帮忙)?'
    r'(?:搀扶|扶着?|搀着)(?:我|老人|他|她)?(?:一下|一把|走(?:路|走)?|散步)?')
_NO_ASSISTANCE = re.compile(r'(?:不需要|不用|无需|不要|别)(?:搀扶|扶着?|搀着)(?:我|老人|他|她)?')
_LANGUAGE = re.compile(r'(?:护工)?(?:必须|需要|要)会(?:讲|说)(.+)')
_WALK_DIFFICULTY = re.compile(r'走不稳|走路不稳|容易摔|腿脚不便')
_GO_OUT = re.compile(r'出去|出门|外出|散步|走走')


# 统一服务项目名称的比较形式。供 walking_item、walking_clarifications 调用。
def _item_key(item):
    return unicodedata.normalize('NFKC', item).strip().rstrip('。.!！').strip()


_SKILL_BY_ITEM = {}
for _skill in sorted(SKILLS):
    for _label in (_skill, *ALIASES.get(_skill, ())):
        _SKILL_BY_ITEM[_item_key(_label)] = _skill


# 识别条目描述的陪走服务。供 reviewed_service_type、item_requirements 调用。
def walking_item(item):
    """Recognize complete walking clauses. Keep additional actions visible for review."""
    action, *details = (clause.strip() for clause in re.split(r'[,;。]', _item_key(item)))
    language = None
    if details and (match := _LANGUAGE.fullmatch(details[-1])):
        language = basic_language(match[1])
        if language:
            details.pop()
    if _WALK.fullmatch(action):
        if not details or (len(details) == 1 and _NO_ASSISTANCE.fullmatch(details[0])):
            return 'COMPANIONSHIP', language
        if len(details) == 1 and _WALK_ASSISTANCE.fullmatch(details[0]):
            return 'MOBILITY_ASSISTANCE', language
    if not details and ('走' in action or '散步' in action) and _WALK_ASSISTANCE.fullmatch(action):
        return 'MOBILITY_ASSISTANCE', language
    return None, None


# 按核定项目确定任务的服务类别。供 walking_clarifications、compile_task 调用。
def reviewed_service_type(items, selected):
    categories = {walking_item(item)[0] for item in items}
    return next(iter(categories)) if len(categories) == 1 and None not in categories else selected


# 提取陪走服务中的语言条件。供 compile_task、_upgrade_walk_matching 调用。
def walking_languages(items):
    return [language for _, language in map(walking_item, items) if language]


# 列出陪走描述中仍须澄清的问题。供 compile_task、_upgrade_walk_matching 调用。
def walking_clarifications(items, selected=None):
    questions = dict.fromkeys(condition['question'] for condition in item_requirements(items).values()
                              if 'question' in condition)
    if (selected == 'MOBILITY_ASSISTANCE' and reviewed_service_type(items, selected) == 'COMPANIONSHIP'
            and not any(_NO_ASSISTANCE.fullmatch(clause.strip()) for item in items
                        for clause in re.split(r'[,;。]', _item_key(item)))):
        questions[WALK_CLARIFICATION] = None
    return list(questions)


# 从审核项目推导匹配所需技能。供 walking_clarifications、compile_task 调用。
def item_requirements(items, *, legacy=False):
    """Reuse recognized services and skills, leaving other items for individual review."""
    result = {}
    for item in items:
        key = _item_key(item)
        skill = _SKILL_BY_ITEM.get(key)
        if not legacy:
            category, _ = walking_item(item)
            if category == 'COMPANIONSHIP':
                result.setdefault(ORDINARY_WALK, dict(item=item, skill='普通陪伴', ordinary=True))
                continue
            if category == 'MOBILITY_ASSISTANCE':
                skill = '搀扶行走'
        requirement = SKILL_PREFIX + skill if skill else CUSTOM_PREFIX + sha256(key.encode()).hexdigest()
        description = dict(item=item, skill=skill)
        if not legacy and not skill and _WALK_DIFFICULTY.search(key) and _GO_OUT.search(key):
            description['question'] = WALK_CLARIFICATION
        result.setdefault(requirement, description)
    return result


# 读取护工档案对指定技能的核实结果。供 admission_facts、review_admission.operation 调用。
def profile_skill_value(profile, requirement):
    review = profile.get('care_skill_review', {})
    if requirement == ORDINARY_WALK:
        return '陪同外出' not in review.get('excluded', [])
    if not requirement.startswith(SKILL_PREFIX):
        return None
    skill = requirement.removeprefix(SKILL_PREFIX)
    if skill in review.get('excluded', []):
        return False
    if skill in review.get('confirmed', []):
        return True
    return None
