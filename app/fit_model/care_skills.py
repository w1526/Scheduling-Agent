"""Service items used to match reviewed, task-independent care skills."""

from hashlib import sha256
import unicodedata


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
    '陪同外出': ('陪同散步', '陪伴散步'),
}
SKILL_PREFIX = 'CARE_SKILL/'
CUSTOM_PREFIX = 'CARE_ITEM/'


def _item_key(item):
    return unicodedata.normalize('NFKC', item).strip().rstrip('。.!！').strip()


_SKILL_BY_ITEM = {}
for _skill in sorted(SKILLS):
    for _label in (_skill, *ALIASES.get(_skill, ())):
        _SKILL_BY_ITEM[_item_key(_label)] = _skill


def item_requirements(items):
    """Only resolve explicit aliases. Staff can verify ambiguous/custom text per task."""
    result = {}
    for item in items:
        key = _item_key(item)
        skill = _SKILL_BY_ITEM.get(key)
        requirement = SKILL_PREFIX + skill if skill else CUSTOM_PREFIX + sha256(key.encode()).hexdigest()
        result.setdefault(requirement, dict(item=item, skill=skill))
    return result


def profile_skill_value(profile, requirement):
    if not requirement.startswith(SKILL_PREFIX):
        return None
    skill = requirement.removeprefix(SKILL_PREFIX)
    review = profile.get('care_skill_review', {})
    if skill in review.get('excluded', []):
        return False
    if skill in review.get('confirmed', []):
        return True
    return None
