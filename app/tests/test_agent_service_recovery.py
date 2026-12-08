import pytest

from fit_model.agent.agent_model import ModelUnavailable
from fit_model.matching.care_skills import CUSTOM_PREFIX, ORDINARY_WALK, item_requirements
from fit_model.matching.engine import timestamp
from fit_model.workflow import Workflow


NOW = '2026-11-25T12:57:24+08:00'
WALK = '今天下午来个人跟我一起去散步\n'


# 准备可创建助手草稿的测试夹具。由 pytest 在请求 start_draft 夹具的用例运行前调用。
@pytest.fixture
def start_draft(tmp_path):
    # 创建临时工作流、老人档案和会话。在 start_draft 的处理过程中使用。
    def start(model):
        # 供 Workflow.now 读取固定的测试时刻。
        workflow = Workflow(tmp_path/'agent.sqlite3', clock=lambda: timestamp(NOW),
                            automatic_travel=False, agent_model=model)
        actor = workflow.create_account(dict(username='test-family', password='test-password1'), 'FAMILY')['id']
        profile = workflow.create_elder_profile(dict(request_id='profile', name='测试老人', submitted_by='SELF',
            contact_name='测试联系人', phone='13800138000', location='测试服务地址'), actor)
        session = workflow.create_agent_session(dict(request_id='draft', elder_id=profile['elder_id']), actor)

        # 向测试会话发送用户文本。在 start_draft.start 的处理过程中使用。
        def send(text):
            nonlocal session
            session = workflow.send_agent_message(dict(request_id='message-'+str(session['version']),
                session_id=session['session_id'], expected_version=session['version'], text=text), actor)
            return session

        return workflow, actor, send

    return start


class IntakeModel:
    # 为模型替身装入可控的提取函数。创建 IntakeModel 实例时调用。
    def __init__(self, extract_fields):
        self.extract_fields = extract_fields
        self.calls = []

    # 提供模型替身的可用状态。供测试中的需求助手读取模型状态。
    def public_status(self):
        return {'configured': True}

    # 记录提取调用并交给用例提供的函数。供 _run_agent_model 在测试中取得预设的提取结果。
    def extract(self, context):
        self.calls.append(context)
        latest = context['messages'][-1]
        values = self.extract_fields(context)
        fields = []
        for key, value in values.items():
            if context.get('service_review') and key == 'items':
                fields.extend(dict(field=key, message_id=latest['message_id'], excerpt=item) for item in value)
            else:
                fields.append(dict(field=key, value=value, message_id=latest['message_id'], excerpt=latest['text'].strip()))
        return {'fields': fields}


# 验证服务复核仅补足缺失字段并可提交。由 pytest 收集并执行，使用 start_draft 夹具。
@pytest.mark.parametrize('request_text,item,category,first_fields,requested_fields', [
    (WALK, '散步', 'COMPANIONSHIP', {'service_type': 'COMPANIONSHIP'}, ['items']),
    ('今天下午想找个人陪我在小区里溜达一圈', '在小区里溜达一圈', 'COMPANIONSHIP', {}, ['items', 'service_type']),
    ('今天下午想请人把助行架的轮子擦干净', '把助行架的轮子擦干净', 'LIFE_CARE',
     {'service_type': 'LIFE_CARE'}, ['items']),
    ('今天下午想请人帮我从藤椅挪到轮椅上', '从藤椅挪到轮椅上', 'MOBILITY_ASSISTANCE',
     {'items': ['从藤椅挪到轮椅上']}, ['service_type']),
    (WALK, '散步', 'COMPANIONSHIP', {'start': '2026-11-25T14:00:00+08:00'}, ['items', 'service_type']),
])
def test_review_recovers_only_missing_service_fields(start_draft, request_text, item, category,
                                                      first_fields, requested_fields):
    # 按调用阶段返回初提取和复核字段。在 test_review_recovers_only_missing_service_fields 的处理过程中使用。
    def fields(context):
        if review := context.get('service_review'):
            assert review == requested_fields
            values = {'items': [item], 'service_type': category}
            return {key: values[key] for key in review}
        if context['messages'][-1]['text'] == request_text:
            return first_fields
        assert context['draft']['items'] == [item]
        return {'start': '2026-11-25T15:00:00+08:00', 'duration_minutes': 40}

    model = IntakeModel(fields)
    workflow, actor, send = start_draft(model)
    first = send(request_text)
    assert first['fields']['items'] == [item] and first['fields']['service_type'] == category
    assert 'start' not in first['fields'] and 'duration_minutes' not in first['fields']
    assert item in first['sources']['items']['excerpt']
    question = first['messages'][-1]['text']
    assert '今天下午具体几点方便开始' in question and '大约需要多长时间' in question
    assert item in question and len(model.calls) == 2

    second = send('下午3点，40分钟。')
    assert second['readiness']['ready'] and len(model.calls) == 3
    assert second['readiness']['intake_end'] == '2026-11-25T16:20:00+08:00'
    submitted = workflow.submit_agent_request(dict(request_id='submit', session_id=second['session_id'],
        expected_version=second['version'], declaration=True), actor)
    assert submitted['submission']['status'] == 'PENDING'
    assert submitted['readiness']['intake_end'] == second['readiness']['intake_end']
    record, = workflow.inspect('local-admin')['intake']
    assert record['data']['items'] == [item] and record['system_review']['item_review'] is None
    assert record['data']['end'] == second['readiness']['intake_end']
    assert record['data']['duration_minutes'] == 40
    requirement, = item_requirements(record['data']['items'])
    assert requirement == ORDINARY_WALK if category == 'COMPANIONSHIP' else requirement.startswith(CUSTOM_PREFIX)


# 验证缺少截止时刻时推算时间窗且尊重用户给定的上限。由 pytest 收集并执行，使用 start_draft 夹具。
@pytest.mark.parametrize('text,start,limits,expected_end', [
    ('今天下午3点开始，大约1个小时。', '15:00:00', {}, '25T17:00:00'),
    ('今天下午3点开始，最晚16:00结束，做1个小时。', '15:00:00',
     {'end': '2026-11-25T16:00:00+08:00'}, '25T16:00:00'),
    ('今天必须下午3点整开始，做1个小时。', '15:00:00',
     {'latest_start': '2026-11-25T15:00:00+08:00'}, '25T16:00:00'),
    ('今天23:30开始，大约1个小时。', '23:30:00', {}, '26T01:30:00'),
])
def test_draft_uses_two_durations_unless_user_gives_time_limit(start_draft, text, start, limits, expected_end):
    # 供 IntakeModel.extract 返回测试用的陪伴需求和开始时刻。
    model = IntakeModel(lambda _: dict(service_type='COMPANIONSHIP', items=['散步'],
                                       start=f'2026-11-25T{start}+08:00', duration_minutes=60, **limits))
    workflow, actor, send = start_draft(model)
    draft = send('请陪我散步。'+text)
    assert draft['readiness']['ready']
    assert draft['readiness']['intake_end'] == f'2026-11-{expected_end}+08:00'
    assert draft['readiness']['duration_minutes'] == 60
    if not limits:
        edited = workflow.save_agent_draft(dict(request_id='edit-duration', session_id=draft['session_id'],
            expected_version=draft['version'], fields={'duration_minutes': 30}), actor)
        assert 'end' not in edited['fields']
        difference = timestamp(edited['readiness']['intake_end']) - timestamp(edited['fields']['start'])
        assert difference.total_seconds() == 60 * 60


# 验证复核失败时保留首次结果并继续追问。由 pytest 收集并执行，使用 start_draft 夹具。
@pytest.mark.parametrize('failure', ['no-evidence', 'unsupported-item', 'unrelated-field', 'unavailable'])
def test_review_failure_preserves_first_pass_and_asks_for_missing_service(start_draft, failure):
    # 模拟首次提取成功而复核失败。在 test_review_failure_preserves_first_pass_and_asks_for_missing_service 的处理过程中使用。
    def fields(context):
        if not context.get('service_review'):
            return {'service_type': 'COMPANIONSHIP'}
        if failure == 'unavailable':
            raise ModelUnavailable('MODEL_UNAVAILABLE')
        return {
            'no-evidence': {},
            'unsupported-item': {'items': ['散步']},
            'unrelated-field': {'start': '2026-11-25T15:00:00+08:00'},
        }[failure]

    model = IntakeModel(fields)
    _, _, send = start_draft(model)
    draft = send('想找人帮忙，时间定在下午3点')
    assert draft['fields']['service_type'] == 'COMPANIONSHIP' and 'items' not in draft['fields']
    assert 'start' not in draft['fields'] and '具体帮您做些什么' in draft['readiness']['question']
    assert len(model.calls) == 2


# 验证首次提取失败时不会用关键词填入服务项目。由 pytest 收集并执行，使用 start_draft 夹具。
def test_unavailable_first_pass_never_fills_items_from_keywords(start_draft):
    # 模拟模型不可用。在 test_unavailable_first_pass_never_fills_items_from_keywords 的处理过程中使用。
    def unavailable(_):
        raise ModelUnavailable('MODEL_UNAVAILABLE')

    model = IntakeModel(unavailable)
    _, _, send = start_draft(model)
    draft = send(WALK)
    assert draft['model_outcome'] == 'UNAVAILABLE' and 'items' not in draft['fields']
    assert len(model.calls) == 1


# 验证每个服务项目保留自己的原文证据。由 pytest 收集并执行，使用 start_draft 夹具。
def test_service_review_keeps_each_item_with_own_verbatim_excerpt(start_draft):
    items = ['替我擦干净助行架的轮子', '帮我把常用的东西放到手边']
    # 供 IntakeModel.extract 按初次提取或项目复核返回对应数据。
    model = IntakeModel(lambda context: {'items': items} if context.get('service_review') else {'service_type': 'LIFE_CARE'})
    _, _, send = start_draft(model)
    draft = send('今天下午想请人'+'，再'.join(items)+'。')
    assert draft['fields']['items'] == items
    assert [source['excerpt'] for source in draft['sources']['items']['item_sources']] == items
