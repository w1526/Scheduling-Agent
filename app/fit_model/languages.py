"""Exact language labels and aliases; no inference of fluency or certificates."""
import re
import unicodedata

ALIASES = {
    '普通话': ('普通话', '普通話', '国语', '國語', 'mandarin', 'putonghua'),
    '上海话': ('上海话', '上海話', '沪语', '滬語', 'shanghainese'),
    '粤语': ('粤语', '粵語', '广东话', '廣東話', 'cantonese'),
    '英语': ('英语', '英語', '英文', 'english'),
    '闽南语': ('闽南语', '閩南語', '闽南话', '閩南話'),
    '客家话': ('客家话', '客家話', '客家语', '客家語'),
    '四川话': ('四川话', '四川話'),
    '日语': ('日语', '日語', '日文', 'japanese'),
    '韩语': ('韩语', '韓語', '韩文', 'korean'),
    '法语': ('法语', '法語', '法文', 'french'),
    '德语': ('德语', '德語', '德文', 'german'),
    '俄语': ('俄语', '俄語', '俄文', 'russian'),
    '西班牙语': ('西班牙语', '西班牙語', 'spanish'),
}


def label_key(value):
    return ''.join(unicodedata.normalize('NFKC',value).strip().casefold().split())


LOOKUP={label_key(alias):language for language,aliases in ALIASES.items() for alias in aliases}


def basic_language(value):
    """Only a whole, known label can be moved out of professional requirements."""
    return LOOKUP.get(label_key(value))


def normalize_language(value):
    return basic_language(value) or unicodedata.normalize('NFKC',value).strip()


def normalize_languages(values):
    return list(dict.fromkeys(normalize_language(value) for value in values))


def split_requirements(professional,languages):
    credentials=[];communication=normalize_languages(languages)
    for value in professional:
        language=basic_language(value)
        if language:communication.append(language)
        else:credentials.append(value)
    return list(dict.fromkeys(credentials)),list(dict.fromkeys(communication))


def is_credential_requirement(value):
    return bool(re.search(r'等级|证书|资格|[一二三四五六七八九十1-9]级|甲等|乙等|CET[- ]?[46]|IELTS|TOEFL',value,re.I))
