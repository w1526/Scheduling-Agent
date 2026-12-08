"""Read-only recall of confirmed service times and explicit time preferences."""
from datetime import date, datetime, timedelta
import json
import re

from .agent_contracts import CLOCK_TIME, LOCAL, RELATIVE_DAYS, _active_dates, agent_form_state
from ..matching.engine import canonical, timestamp


HISTORY_CUE = re.compile(
    r'(?:像|照|按照|按|和|跟|同|比)(?:照)?(?:之前|以前|过去|上回|上次|原来|往常|平常|平时|以往|平日)'
    r'|(?:上回|上次|之前|以前|往常|平常|平时|以往)(?:.{0,12})(?:一样|相同|那个时间|那样)'
    r'|照常|照旧')
USUAL = re.compile(r'往常|平常|平时|平日|照常|照旧')
NEGATIVE = re.compile(r'不想|不用|不要|不按|不照|不同|不一样|别|取消')
DENY = re.compile(r'^(?:不|不对|不是|不要了|算了|取消|改成|改为|换个时间)(?:[，,。！!、]|$)|^(?:改成|改为|这次改)')
YES = re.compile(r'(?:对的?|是的?|好(?:的|啊)?|可以|确认|没问题|就这样|就按这个时间(?:来)?)[。！!\s]*')
REMEMBER = re.compile(r'记住(?:这个|这次的|这个服务的)?(?:服务)?时间|以后(?:这项服务)?都(?:按|用)?这个时间')
CHOICE = re.compile(r'(?:选|第)?\s*([1-3一二三])(?:个|项)?[。！!\s]*')
ISO_DAY = re.compile(r'(?<!\d)\d{4}-\d{1,2}-\d{1,2}(?!\d)')
WEEKDAY = re.compile(r'(?<!上)([下这本]?)(?:周|星期)([一二三四五六日天])')
WEEKDAYS = dict(zip('一二三四五六日天', (0, 1, 2, 3, 4, 5, 6, 6)))
NUMBERS = dict(zip('零一二三四五六七八九', range(10)), 两=2)
DURATION = re.compile(r'(半)(?:个)?小时|([\d一二两三四五六七八九十]+)(?:个)?小时(?:(半)|([\d零一二两三四五六七八九十]+)分钟)?|([\d零一二两三四五六七八九十]+)分钟')
ITEM_PREFIX = re.compile(r'^(?:协助|陪同|陪伴|帮忙|帮我|提供)+')
MAX_CHOICES = 3


# 判断当前消息是否在引用以往服务。供 _answer_history_recall、send_agent_message 调用。
def recall_mode(text):
    for clause in re.split(r'[，。！？；,;!\n]', text):
        if HISTORY_CUE.search(clause) and not NEGATIVE.search(clause):
            return 'USUAL' if USUAL.search(clause) else 'LAST'
    return None


# 从消息中识别用户希望安排的日期。供 _start_history_recall、_answer_history_recall 调用。
def requested_day(message):
    text = message['text']
    sent = timestamp(message['sent_at']).astimezone(LOCAL).date()
    values, _ = _active_dates(text)
    values.update(ISO_DAY.findall(text))
    days = set()
    for value in values:
        try:
            if value in RELATIVE_DAYS:
                days.add(sent + timedelta(days=RELATIVE_DAYS[value]))
            else:
                parts = [int(part) for part in re.findall(r'\d+', value)]
                days.add(date(*(parts if len(parts) == 3 else [sent.year, *parts])))
        except ValueError:
            return None
    for week, weekday in WEEKDAY.findall(text):
        delta = WEEKDAYS[weekday] - sent.weekday()
        days.add(sent + timedelta(days=delta + 7 if week == '下' else delta if week else delta % 7))
    return next(iter(days)).isoformat() if len(days) == 1 else None


# 解析文本中的数量表达。供 explicit_duration、_answer_history_recall 调用。
def _number(value):
    if value.isdecimal():
        return int(value)
    left, tens, right = value.partition('十')
    if tens:
        return 10 * NUMBERS.get(left, 1) + NUMBERS.get(right, 0)
    return NUMBERS.get(value, 0)


# 识别用户明说的服务时长。供 _start_history_recall、_answer_history_recall 调用。
def explicit_duration(message):
    matches = list(DURATION.finditer(message['text']))
    if len(matches) != 1:
        return None
    match = matches[0]
    half, hours, extra_half, extra, minutes = match.groups()
    value = 30 if half else 60 * _number(hours or '0') + (
        30 if extra_half else _number(extra or minutes or '0'))
    if 15 <= value <= 1440:
        return value, dict(kind='USER_INPUT', message_id=message['message_id'],
                           sent_at=message['sent_at'], excerpt=match.group())
    return None


# 生成便于比较的服务项目名称。供 _service_key、matching_choices 调用。
def _item_key(text):
    return ITEM_PREFIX.sub('', re.sub(r'\W+', '', text.lower())) or text


# 为历史服务生成比较键。供 _confirmed_service_history、_remember_service_time 调用。
def _service_key(item):
    return canonical([item['service_type'], sorted({_item_key(text) for text in item['items']})])


# 筛选与本次表达相符的历史选项。供 _confirm_history_recall、recall_service_history 调用。
def matching_choices(candidates, items, service_type=None):
    keys = [_item_key(item) for item in items if item.strip()]
    return [candidate for candidate in candidates
            if (not service_type or service_type == candidate['service_type'])
            and all(any(key in target or target in key for target in map(_item_key, candidate['items']))
                    for key in keys)]


# 按选定历史记录推导本次时间安排。供 history_question、_confirm_history_recall 调用。
def history_schedule(candidate, day, duration, now):
    start = datetime.fromisoformat(f"{day}T{candidate['clock']}").replace(tzinfo=LOCAL)
    if start <= timestamp(now):
        return None
    return dict(start=start.isoformat(), end=(start + timedelta(minutes=duration)).isoformat(),
                duration_minutes=duration)


# 构造引导用户确认历史选项的问题。供 _start_history_recall、_answer_history_recall 调用。
def history_question(state, now):
    candidates = state['choices']
    if len(candidates) > 1:
        options = '；'.join(f"{i}. {'、'.join(c['items'])} {c['clock']}"
                           for i, c in enumerate(candidates, 1))
        return f'有几项历史服务可以参考：{options}。您指哪一项？可以回复服务名称或序号。'
    candidate = candidates[0]
    label = '您确认过的常用时间' if candidate['kind'] == 'PREFERENCE' else '上次确认的时间'
    items = '、'.join(candidate['items'])
    duration = state.get('duration') or candidate['duration']
    description = f'{items}{label}是 {candidate["clock"]}，{candidate["duration"]} 分钟。'
    if not state['day'] or not history_schedule(candidate, state['day'], duration, now):
        state['day'] = None
        return description + '这次想约哪一天？'
    return description + f'这次是 {state["day"]} {candidate["clock"]}，{duration} 分钟，对吗？'


class AgentHistoryMixin:
    # 查找可复用记录并开启历史服务确认。供 _run_agent_model 调用。
    def _start_history_recall(self, db, session, actor, message, mode, tool_items):
        fields = session['fields']
        items = list(dict.fromkeys([*fields.get('items', []), *tool_items]))
        choices = self.recall_service_history(db, session, actor, mode, items, fields.get('service_type'))
        self.audit(db, actor, 'agent_history_lookup', dict(session_id=session['session_id'],
                   message_id=message['message_id'], mode=mode, candidate_count=len(choices)))
        if not choices:
            label = '经确认的常用时段' if mode == 'USUAL' else '符合这项服务的历史安排'
            return f'还没找到{label}。您这次想约哪一天、几点开始，大约需要多久？'
        state = dict(mode=mode, choices=choices, day=requested_day(message))
        if duration := explicit_duration(message):
            state.update(duration=duration[0], duration_source=duration[1])
        elif (fields.get('duration_minutes') and
              (duration_source := session['sources'].get('duration_minutes', {})).get('kind')
              in ('USER_INPUT', 'MODEL_CANDIDATE', 'HISTORY_CONFIRMED')):
            state.update(duration=fields['duration_minutes'], duration_source=duration_source)
        session['history_recall'] = state
        state['question'] = history_question(state, self.now())
        return state['question']

    # 处理用户对历史服务选项的回复。供 send_agent_message.operation 调用。
    def _answer_history_recall(self, db, session, actor, message):
        state = session.get('history_recall')
        answer = message['text'].strip()
        if not state:
            if not REMEMBER.fullmatch(answer.rstrip('。！!')):
                return None
            if self._remember_service_time(db, session, actor, message):
                return '已把这项服务的时间记为常用时段。'
            return '请先说清服务内容、具体开始时间和时长，再告诉我记住这个时间。'
        if DENY.search(answer) or recall_mode(answer) or CLOCK_TIME.search(answer):
            session.pop('history_recall')
            return None

        changed = False
        if day := requested_day(message):
            state['day'] = day
            changed = True
        if duration := explicit_duration(message):
            state.update(duration=duration[0], duration_source=duration[1])
            changed = True
        choices = state['choices']
        if len(choices) > 1:
            option = CHOICE.fullmatch(answer)
            if option and 1 <= _number(option[1]) <= len(choices):
                state['choices'] = [choices[_number(option[1]) - 1]]
                changed = True
            else:
                matches = [c for c in choices if any(
                    _item_key(item) in answer for item in c['items'])]
                if len(matches) == 1:
                    state['choices'] = matches
                    changed = True
        parts = re.split(r'[，,。]', answer, maxsplit=1)
        remember = len(parts) == 2 and REMEMBER.fullmatch(parts[1].strip(' 。！!'))
        affirmed = YES.fullmatch(answer) or (remember and YES.fullmatch(parts[0].strip()))
        if affirmed and not changed and len(choices) == 1 and state['day']:
            return self._confirm_history_recall(db, session, actor, message, state, bool(remember))
        if changed or affirmed:
            state['question'] = history_question(state, self.now())
            return state['question']
        return None

    # 将经用户确认的历史服务资料带入本次需求。供 _answer_history_recall 调用。
    def _confirm_history_recall(self, db, session, actor, message, state, remember):
        candidate = state['choices'][0]
        fields, sources = session['fields'], session['sources']
        if not matching_choices([candidate], fields.get('items', []), fields.get('service_type')):
            session.pop('history_recall')
            return '当前草稿的服务与参考记录不同。请重新说明这次要做的服务和时间。'
        current = self.recall_service_history(db, session, actor, state['mode'],
                                              candidate['items'], candidate['service_type'])
        if candidate not in current:
            session.pop('history_recall')
            return '参考的服务记录已有变化。请重新说要参考哪项服务，或告诉我这次的时间。'
        schedule = history_schedule(candidate, state['day'], state.get('duration') or candidate['duration'], self.now())
        if not schedule:
            state['question'] = history_question(state, self.now())
            return state['question']
        source = dict(kind='HISTORY_CONFIRMED', message_id=message['message_id'],
                      sent_at=message['sent_at'], excerpt=message['text'], history=candidate)
        for key in ('service_type', 'items'):
            if not fields.get(key) and not session.get('service_type_review'):
                fields[key], sources[key] = candidate[key], source
        fields.pop('latest_start', None)
        sources.pop('latest_start', None)
        fields.update(schedule)
        sources.update({key: source for key in schedule})
        if state.get('duration_source'):
            sources['duration_minutes'] = state['duration_source']
        session.pop('history_recall')
        self.audit(db, actor, 'agent_history_confirmed', dict(session_id=session['session_id'],
                   message_id=message['message_id'], assignment_id=candidate.get('assignment_id'),
                   preference_message_id=candidate.get('message_id')))
        remembered = remember and self._remember_service_time(db, session, actor, message)
        _, ready = agent_form_state(session, self._agent_messages(db, session['session_id']), self.now())
        prefix = '已记为这项服务的常用时段。' if remembered else '已按您的确认填入本次时间。'
        return prefix + ready['question']

    # 查询可供本次需求参考的服务历史。供 _start_history_recall、_confirm_history_recall 调用。
    def recall_service_history(self, db, session, actor, mode, items=(), service_type=None):
        """Retrieve records for the service recipient bound to this authorized conversation."""
        elder = session['elder_id']
        self._agent_profile(db, elder, actor)
        if mode == 'USUAL':
            rows = db.execute('SELECT body FROM agent_service_time_preferences WHERE elder_id=? AND owner=? ORDER BY rowid DESC',
                              (elder, actor))
            candidates = [json.loads(row['body']) for row in rows]
        else:
            candidates = self._confirmed_service_history(db, session, actor)
        matches = matching_choices(candidates, items, service_type)
        return matches[:MAX_CHOICES]

    # 读取已经确认的历史服务信息。供 recall_service_history 调用。
    def _confirmed_service_history(self, db, session, actor):
        rows = db.execute("""
            SELECT intake.body AS request, assignment.body AS assignment, assignment.id AS assignment_id
              FROM intake_submissions AS intake JOIN assignments AS assignment
                ON assignment.task_id=json_extract(intake.body,'$.entity_id')
             WHERE intake.kind='TASK' AND intake.status='APPROVED'
               AND json_extract(intake.body,'$.elder_id')=?
               AND assignment.status IN ('COMMITTED','COMPLETED','IN_PROGRESS','PAUSED')
            """, (session['elder_id'],))
        candidates = []
        now = timestamp(self.now())
        for row in rows:
            record, assignment = json.loads(row['request']), json.loads(row['assignment'])
            if (record['submission_id'] == session.get('revision_submission_id') or
                    record.get('closure') or not self._agent_request_visible(record, actor, db=db)):
                continue
            data = record['data']
            if not data.get('items') or not data.get('service_type') or not assignment.get('confirmed_at'):
                continue
            try:
                start = timestamp(assignment['start']).astimezone(LOCAL)
                duration = (timestamp(assignment['end']) - start).total_seconds() / 60
            except (KeyError, TypeError, ValueError):
                continue
            if start >= now or not duration.is_integer() or not 15 <= duration <= 1440:
                continue
            candidates.append(dict(kind='ASSIGNMENT', service_type=data['service_type'], items=data['items'],
                clock=start.strftime('%H:%M'), duration=int(duration), previous_start=start.isoformat(),
                submission_id=record['submission_id'], request_version=record['version'],
                assignment_id=row['assignment_id'], assignment_version=assignment.get('assignment_version', 1)))
        latest = {}
        # 为 sorted 提供上次服务开始时间，优先展示最近的候选记录。
        for candidate in sorted(candidates, key=lambda item: item['previous_start'], reverse=True):
            latest.setdefault(_service_key(candidate), candidate)
        return list(latest.values())

    # 记录本次确认的服务时间供后续引用。供 _answer_history_recall、_confirm_history_recall 调用。
    def _remember_service_time(self, db, session, actor, message):
        fields = session['fields']
        if session.get('service_type_review') or not all(
                fields.get(key) for key in ('start', 'duration_minutes', 'service_type', 'items')):
            return False
        if fields.get('latest_start') and fields['latest_start'] != fields['start']:
            return False
        start = timestamp(fields['start']).astimezone(LOCAL)
        if start <= timestamp(self.now()):
            return False
        if fields.get('end') and timestamp(fields['end']) != start + timedelta(minutes=fields['duration_minutes']):
            return False
        candidate = dict(kind='PREFERENCE', service_type=fields['service_type'], items=fields['items'],
                         clock=start.strftime('%H:%M'), duration=fields['duration_minutes'],
                         session_id=session['session_id'], message_id=message['message_id'],
                         confirmed_at=message['sent_at'])
        db.execute("""INSERT INTO agent_service_time_preferences(elder_id,owner,service_key,body)
                      VALUES(?,?,?,?) ON CONFLICT(elder_id,owner,service_key) DO UPDATE SET body=excluded.body""",
                   (session['elder_id'], actor, _service_key(candidate), canonical(candidate)))
        return True
