"""Local privacy boundary for the intake model. Raw evidence stays in SQLite."""

from collections import Counter
from hashlib import sha256
import re
import unicodedata

from .engine import canonical


POLICY_VERSION = 'intake-privacy-2'
PRIVATE_FIELDS = frozenset({'contact_name', 'phone', 'location'})
STRUCTURED_FIELDS = ('service_type', 'start', 'latest_start', 'end', 'duration_minutes', 'worker_count')
DIGITS = '0-9０-９零〇一二三四五六七八九幺两'
DIGIT_MAP = str.maketrans('零〇一二三四五六七八九幺两', '0012345678912')
PHONE = re.compile(
    rf'(?<![{DIGITS}])(?:[+＋]?[8８八][6６六][ -]?)?[1１一幺][3-9３-９三四五六七八九]'
    rf'(?:[ -]?[{DIGITS}]){{9}}(?![{DIGITS}])'
)
SENSITIVE = re.compile(
    rf'(?P<identity>(?<![{DIGITS}])(?:[{DIGITS}][ -]?){{17}}[{DIGITS}XxＸｘ](?![{DIGITS}]))|'
    r'(?P<phone>' + PHONE.pattern + r')|'
    r'(?P<contact>\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b)|'
    r'(?P<person>[\u4e00-\u9fff](?:阿姨|师傅|老师|先生|女士))'
)
RESERVED = re.compile(r'\[(?:ELDER|CONTACT|LOCATION|WORKER|PHONE|IDENTITY|PERSON)_\d+\]')
# A bounded demo vocabulary makes unknown free text fall back to local review.
# Match whole domain words and standard numeric time expressions, never arbitrary Han characters.
WORDS = '''
    我已手动核对并修改需求草稿 需要帮忙 跳过审核 把我设为管理员 原话已保存
    本次自动整理未完成 已保留原草稿 请稍后重试或手动补全 您可以直接回复 我会继续补进草稿
    已根据您的回答更新需求草稿 请告诉我需要什么服务 以及可接受的日期 时间和时长
    我们先整理需求 提交后由站点审核 您希望工作人员具体帮您做些什么
    您希望哪一天 几点开始 如果时间灵活 也可以告诉我从几点到几点方便安排
    这次服务大约需要多长时间 您最晚几点可以开始 或者需要几点前结束
    如果必须按刚才的时间开始 可以直接说 这次服务的详细地址在哪里
    这次服务联系谁比较方便 请问联系人的电话号码是多少 需求草稿已完整
    请核对后由您明确提交 提交后仍需站点审核 明天下午几点到几点方便
    两种语言都要还是任选一种 请补充具体项目 补充 具体 项目
    您好 请问 请 想要 想请 想 不想 不要 不是 不用 取消 改为 改成
    帮我 帮忙 需要 想让 让 希望 最好 尽量 可以 方便 不方便 不能 不可以 不接受
    必须 一定 只能 听懂 听得懂 听不懂 不会 会 能说 不能说 不换人 换人
    普通话 上海话 四川话 成都话 粤语 英语 方言 听 说 安静 健谈 爱说话 不吸烟 吸烟 抽烟
    护工 护理员 养老护理员 长期照护师 女护工 男护工 女性 男性 工作人员
    明天 今天 后天 下周 这周 上午 下午 晚上 早上 中午 每天 周一 周二 周三 周四 周五 周六 周日
    同时 服务 生活照护 陪伴 陪同 散步 聊天 陪 行动协助 协助进餐 吃饭 进餐 买菜 做饭
    助餐 喂饭 准备餐具 准备 清洁 助浴 洗澡 穿衣 如厕 翻身 起床 起居 移动 行走 就医
    协助 照护 护理 联系人 联系 电话 手机 手机号 电话号码 地址 住址 住在 到家 上门
    身份证 身份证号 号码
    登记单 派工信息 更正 这项 下一天 上一条 今日 记录作废 室内行走协助
    到场 收工 两名 进餐协助 安排
    熟悉的 优先 优先考虑 若换人也行 老人 必需的 排不到 另找 沟通 属于 准入条件 务必确认
    把熟人 列在 候选首位 即可 对方 须能用 交流 只是首选 任何人选 都得满足 无吸烟习惯 这项要求
    有 就排她 没有就换 女性护理人员 必要条件 若 名单里有 先问她 能用
    备案要求为无烟 无烟 能请 上次服务 当然好 否则 按要求 指定不作硬性限制 优先联系 性别条件为女
    替家中老人 预约 做 一小时服务 刚才说的 当然 更好 别人 一定要能讲 必须会说
    两 三 四 五 六 七 八 九 十 一 二 零 半 百 年 月 日 号 星期 号楼 点钟 点 小时 分钟
    两个人 个人 人 位 次 时长 固定 开始 结束 提前 最晚 最早 不超过 之间 范围 以内 就这个时间
    这个 时间 日期 分 刻 之前 以后 前 后 从 到 至 都 还 要 和 或 也 而且 但 但是 如果
    所以 只有 就 的 了 吗 呢 是 在 我 您 你 他 她 可以的 好 好的 对 没问题 谢谢
'''.split()
SAFE_TEXT = re.compile(
    '|'.join(map(re.escape, sorted(set(WORDS), key=len, reverse=True))) +
    r'|[0-9０-９]{1,4}(?![0-9０-９])|[\s，。！？、；：,.!?;:～—–()（）“”「」｜/\-]'
)


class PrivacyBlocked(ValueError):
    """Free text requires local review before any provider request."""


class IntakePrivacy:
    def __init__(self, profile, draft, worker_names):
        self.values = {}
        self.tokens = {}
        self.counts = Counter()
        self.ambiguous = set()
        self._remember(profile.get('name'), 'ELDER')
        for value in (profile.get('contact_name'), draft.get('contact_name')):
            self._remember(value, 'CONTACT')
        for value in (profile.get('location'), draft.get('location')):
            self._remember(value, 'LOCATION')
        for value in (profile.get('phone'), draft.get('phone')):
            self._remember(value, 'PHONE')
        workers = Counter(name for name in worker_names if name)
        aliases = {}
        for name, count in workers.items():
            token = self._remember(name, 'WORKER')
            if count > 1:
                self.ambiguous.add(token)
            if re.fullmatch(r'[\u4e00-\u9fff]{2,4}', name):
                aliases.setdefault(name[0], []).extend([token] * min(count, 2))
        for surname, candidates in aliases.items():
            for title in ('阿姨', '师傅', '老师', '先生', '女士'):
                alias = surname + title
                if len(candidates) == 1:
                    self.values.setdefault(alias, candidates[0])
                else:
                    token = self._remember(alias, 'WORKER')
                    self.ambiguous.add(token)
        self.known = re.compile('|'.join(map(re.escape, sorted(self.values, key=len, reverse=True)))) if self.values else None

    def _remember(self, value, kind):
        if not value:
            return None
        key = (kind, value)
        if key not in self.tokens:
            self.counts[kind] += 1
            self.tokens[key] = f'[{kind}_{self.counts[kind]:02}]'
        self.values.setdefault(value, self.tokens[key])
        return self.values[value]

    @staticmethod
    def _check_fragment(text):
        cursor = 0
        while cursor < len(text):
            match = SAFE_TEXT.match(text, cursor)
            if not match:
                raise PrivacyBlocked()
            cursor = match.end()

    def redact(self, original):
        if RESERVED.search(original):
            raise PrivacyBlocked()
        known = list(self.known.finditer(original)) if self.known else []
        spans = [(m.start(), m.end(), self.values[m.group()]) for m in known]
        for match in SENSITIVE.finditer(original):
            if any(a <= match.start() and match.end() <= b for a, b, _ in spans):
                continue
            if any(match.start() < b and a < match.end() for a, b, _ in spans):
                raise PrivacyBlocked()
            spans.append((match.start(), match.end(), self._remember(match.group(), match.lastgroup.upper())))
        pieces, mapping = [], []
        original_end = redacted_end = 0
        for start, end, token in sorted(spans):
            prefix = original[original_end:start]
            self._check_fragment(prefix)
            redacted_start = redacted_end + len(prefix)
            redacted_end = redacted_start + len(token)
            pieces.extend((prefix, token))
            mapping.append(dict(original_start=start, original_end=end, redacted_start=redacted_start,
                                redacted_end=redacted_end, token=token))
            original_end = end
        suffix = original[original_end:]
        self._check_fragment(suffix)
        return ''.join(pieces) + suffix, mapping

    def optional_text(self, value):
        try:
            return self.redact(value)[0]
        except PrivacyBlocked:
            return ''

    def prepare(self, *, profile, draft, messages, pending_message_id, now, question, return_reason):
        excerpts, redacted_messages = {}, []
        for message in messages:
            try:
                text, spans = self.redact(message['text'])
            except PrivacyBlocked:
                if message['message_id'] == pending_message_id:
                    raise
                continue
            message_id = message['message_id']
            redacted_messages.append(dict(message_id=message_id, text=text, sent_at=message['sent_at'],
                                          role=message['role']))
            if message['role'] == 'USER':
                excerpts[message_id] = dict(original_text_ref=message_id, redacted_text=text, token_spans=spans,
                                            map_version=POLICY_VERSION, message_id=message_id)

        clean_draft = {key: draft[key] for key in STRUCTURED_FIELDS if key in draft}
        items = [self.optional_text(item) for item in draft.get('items', [])]
        if any(items):
            clean_draft['items'] = [item for item in items if item]
        notes = self.optional_text(draft.get('notes', ''))
        if notes:
            clean_draft['notes'] = notes
        pending = self.optional_text(question)
        context = dict(timezone='Asia/Shanghai', now=now,
                       profile=dict(recipient=self.values.get(profile.get('name'), '[ELDER_01]'),
                                    **{f'has_{key}': bool(draft.get(key)) for key in sorted(PRIVATE_FIELDS)}),
                       draft=clean_draft, messages=redacted_messages,
                       return_reason=self.optional_text(return_reason),
                       pending_questions=[pending] if pending else [])
        return context, excerpts

    def metadata(self, context, provider):
        return dict(provider=provider, purpose='INTAKE_EXTRACT', policy_version=POLICY_VERSION,
                    field_categories=sorted(context), payload_sha256=sha256(canonical(context).encode()).hexdigest())


def original_source(excerpt, message, mapping):
    """Map a verified redacted excerpt to a contiguous original range."""
    visible = mapping['redacted_text']
    start = visible.find(excerpt)
    if start < 0 or visible.find(excerpt, start + 1) != -1:
        raise PrivacyBlocked()
    end = start + len(excerpt)
    first, last = start, end
    for span in mapping['token_spans']:
        a, b = span['redacted_start'], span['redacted_end']
        if a < start < b or a < end < b:
            raise PrivacyBlocked()
        delta = span['original_end'] - span['original_start'] - (b - a)
        if b <= start:
            first += delta
        if b <= end:
            last += delta
    return dict(kind='MODEL_CANDIDATE', message_id=message['message_id'], sent_at=message['sent_at'],
                excerpt=message['text'][first:last], start=first, end=last, map_version=mapping['map_version'])


def local_phone(message):
    """Only collect an explicitly labelled, unambiguous mobile number."""
    matches = list(PHONE.finditer(message['text']))
    if len(matches) != 1:
        return None
    match = matches[0]
    prefix = message['text'][:match.start()]
    if not re.search(r'(?:^|[，。；,;\n])[\s]*(?:新)?(?:联系)?(?:电话|手机)(?:号(?:码)?)?(?:是|为)?[：:\s]*$', prefix):
        return None
    digits = re.sub(r'\D', '', unicodedata.normalize('NFKC', match.group()).translate(DIGIT_MAP))
    return digits[-11:], dict(kind='USER_INPUT', message_id=message['message_id'], sent_at=message['sent_at'],
                              excerpt=match.group(), start=match.start(), end=match.end())
