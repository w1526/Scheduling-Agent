"""Translate local review notes to scheduling constraints with explicit task scope."""
import re
from datetime import timedelta
from unicodedata import normalize

from ..matching.engine import timestamp
from ..planner.scheduling import LOCAL, require
from ..web.public_errors import ServiceValidationError


def clarify(message):
    raise ServiceValidationError(message, message)


def interpret_reason(reason, body, snapshot):
    names = {e['fit_input']['task']['task_id']:e['fit_input']['task'].get('elder_name','')
             for e in snapshot['tasks']}
    current = body['task_id']
    base = {a['task_id']:a for a in body['baseline']}
    original = next(a for a in body['plan']['assignments'] if a['task_id']==current)
    clauses = re.split(r'[，,。；;\n]+|并且|同时要求', normalize('NFKC',reason).strip())
    constraints=[]
    for clause in filter(str.strip,clauses):
        phrase=re.sub(r'\s+','',clause)
        phrase=re.sub(r'^(?:演示:|请|希望|要求)+','',phrase)
        mentioned=[k for k,v in names.items() if v and v in phrase and k in {*base,current}]
        if len(mentioned)>1 and not any(k in phrase for k in mentioned):
            clarify('请分句写明每位老人的要求；同名时请使用任务编号。')
        identified=[k for k in {*base,current} if re.search(r'(?<![A-Za-z0-9_-])'+re.escape(k)+r'(?![A-Za-z0-9_-])',phrase)]
        if identified and mentioned and set(identified)!=set(mentioned):
            clarify('姓名和任务编号指向不同需求，请核对退回原因。')
        subjects=identified or mentioned
        if len(subjects)>1:
            clarify('请分句写明每项任务的调整要求。')
        subject=subjects[0] if subjects else current
        if subjects:
            phrase=phrase.replace(names[subject],'') if names[subject] else phrase
            phrase=phrase.replace(subject,'')
        phrase=re.sub(r'^(?:的|请|希望|需要|要求|老人|服务|安排)+','',phrase)
        if re.fullmatch(r'(?:保留|保持|维持|不能动|不要改|不能改)?(?:原先|原来|之前|原定|原有|原)?的?(?:服务)?(?:时间|时段|排班|安排)(?:保持)?(?:不能动|不能变|不要动|不能改动?|不许改|不变|照旧|不调整|不动|别动|固定|不要改)?',phrase) and re.search(r'保留|保持|维持|不能|不许|不要|不变|照旧|不调整|不动|别动|固定',phrase):
            a=base.get(subject) or (original if subject==current else None)
            if not a: clarify('未找到这位老人的原安排，请补充希望保留的服务时段。')
            constraints.append(dict(rule='KEEP_TIME',task_id=subject,start=a['start'],end=a['end'],
                                    label=f"保留{names[subject] or subject}的原时段 "+timestamp(a['start']).astimezone(LOCAL).strftime('%H:%M')+'–'+timestamp(a['end']).astimezone(LOCAL).strftime('%H:%M')))
            continue
        if subject!=current:
            clarify('请写明要为这位老人保留的时间，例如“陈阿姨原来的时间不能动”。')
        if re.fullmatch(r'(?:保留|保持|不要改动?)(?:原方案里)?其他老人(?:的)?(?:原)?安排',phrase):
            constraints.append(dict(rule='KEEP_OTHERS',preserved=list(base.values()),label='保留其他老人的原安排'))
            continue
        matches={
            'LATER':(r'(?:比原方案|再|往后|推迟|延后|太早了?想)?(?:稍?晚(?:一?点|一?些|一点儿)?|推迟|延后)(?:开始|上门|服务|安排)*','比上一版晚开始'),
            'EARLIER':(r'(?:比原方案|再|往前)?(?:稍?早(?:一?点|些)?|提前)(?:开始|上门|服务|安排)*','比上一版早开始'),
            'OTHER_WORKER':(r'(?:换(?:一个|一位|个|位)?(?:其他|别的)?(?:护工|护理员)|(?:不要|不能)(?:再)?用(?:原来|之前|同一位)的?护工)','另换护工'),
            'OTHER_PLAN':(r'(?:换(?:一|个|一个|一种)?(?:方案|安排)|重新安排)','更换时段或人员组合')}
        matched=next(((rule,label) for rule,(pattern,label) in matches.items() if re.fullmatch(pattern,phrase)),None)
        if matched:
            constraints.append(dict(rule=matched[0],label=matched[1]))
            continue
        # Common Chinese clock expressions, including 九点半 and 十四点三十分.
        def numeral(match):
            value=match[0].replace('两','二')
            digits='零一二三四五六七八九'
            if '十' in value:
                tens,units=value.split('十',1)
                if len(tens)>1 or len(units)>1 or '十' in units:return value
                return str((digits.index(tens) if tens else 1)*10+(digits.index(units) if units else 0))
            return ''.join(str(digits.index(ch)) for ch in value)
        phrase=re.sub(r'[零一二三四五六七八九十两]+(?=[点时分])',numeral,phrase).replace('分','')
        clock=r'([01]?\d|2[0-3])(?:[:点时](\d{1,2}|半)?)?'
        span=re.fullmatch(r'(?:改到|改为|只能|只能在|仅能在|可接受)?'+clock+r'(?:至|到|[-–])'+clock+r'(?:之间|服务|上门|可以)*',phrase)
        if span:
            values=list(span.groups())
            day=timestamp(original['start']).astimezone(LOCAL).replace(hour=0,minute=0,second=0,microsecond=0)
            minutes=[30 if v=='半' else int(v or 0) for v in (values[1],values[3])]
            require(max(minutes)<60,'分钟必须小于60')
            start,end=[day+timedelta(hours=int(h),minutes=m) for h,m in zip((values[0],values[2]),minutes)]
            require(start<end,'结束时间须晚于开始时间')
            constraints.append(dict(rule='WINDOW',start=start.isoformat(),end=end.isoformat(),
                                    label=f"服务须在 {start:%H:%M}–{end:%H:%M} 内完成"))
            continue
        clarify('还无法确定这句意见需要怎样改排：“'+clause.strip()+'”。请在原输入框写明要保留谁的时段、换哪类安排，或可服务的起止时间。')
    require(bool(constraints),'请填写退回原因')
    return constraints

def resolve_reason(reason, body, snapshot, model):
    """Use the local interpreter first, then the configured language model for paraphrases."""
    try:
        return interpret_reason(reason,body,snapshot)
    except ServiceValidationError as unclear:
        if not hasattr(model,'conflict_instruction') or not model.public_status().get('configured'):
            raise
        from ..agent.agent_privacy import IntakePrivacy, PrivacyBlocked
        # Only send de-identified scheduling language. Unknown words stay on site.
        words=r'原本|原先|原来|原定|那一?段|照常|照旧|照着|挪动|挪|保持|动不了|动|别|不要|不能|原样|变动|维持|更换|换掉|往后|往前|推后|推迟|延后|提前|晚点|早点|原方案|原安排|本来|时间段|时段|排班|照顾|还是|照旧|不变|暂时|就|吧|算|另外|请|都|再|得|锁定|留给'
        if re.search(r'【|】|@|https?://',reason):raise
        masked=reason
        names={}
        for entry in snapshot['tasks']:
            task=entry['fit_input']['task']
            name=task.get('elder_name')
            if name and name in reason:
                if name in names.values():raise
                names[f'【对象{len(names)+1}】']=name
        for alias,name in sorted(names.items(),key=lambda x:-len(x[1])):
            masked=masked.replace(name,alias)
        check=masked
        for alias in names:check=check.replace(alias,'')
        try:
            for fragment in re.split(words,check):
                IntakePrivacy._check_fragment(fragment)
        except PrivacyBlocked:
            raise unclear
        normalized=model.conflict_instruction(masked)
        if not normalized or set(re.findall(r'【[^】]*】',normalized))!=set(names):
            raise unclear
        for alias,name in names.items():normalized=normalized.replace(alias,name)
        # Numeric conditions must survive paraphrasing; never replace a precise time by "later".
        digits=r'\d+|[零一二三四五六七八九十两]+(?=[点时分刻])'
        if re.findall(digits,reason)!=re.findall(digits,normalized):
            raise unclear
        return interpret_reason(normalized,body,snapshot)
