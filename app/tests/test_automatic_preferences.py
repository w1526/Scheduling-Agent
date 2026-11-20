"""Automatic preferences cross extraction, review and scheduler persistence."""
import pytest
from fit_model.agent_contracts import validate_extraction
from fit_model.intake_preferences import automatic_preferences
from fit_model.workflow import WorkflowError
from tests.test_agent import complete, env, Extractor, submit
from tests.test_intake import setup, approval


def requirement(target='NON_SMOKER', kind='HARD'):
    return dict(category='PREFERENCE', kind=kind, value='必须是不吸烟的护工',
                dimension_id='SMOKING', target=target, message_id='m1', excerpt='必须是不吸烟的护工')


def origin(*requirements):
    messages=[dict(message_id='m1', role='USER', text='必须是不吸烟的护工')]
    _, clean, _=validate_extraction(dict(requirements=list(requirements)), messages)
    return dict(agent_origin=dict(requirements=clean, messages=messages))


def test_structured_extraction_keeps_quote_and_rejects_unknown_mapping():
    result=automatic_preferences(origin(requirement()))
    assert result['choices'][0]['target']=='NON_SMOKER'
    assert result['choices'][0]['source']['excerpt']=='必须是不吸烟的护工'
    with pytest.raises(WorkflowError):
        origin(requirement('UNSUPPORTED'))


def test_conflicts_and_unmapped_requirements_stay_pending():
    result=automatic_preferences(origin(requirement(), requirement('SMOKER')))
    assert not result['choices'] and len(result['pending'])==2
    r=requirement();r.pop('dimension_id');r.pop('target')
    assert automatic_preferences(origin(r))['pending']
    record=origin(requirement());record['agent_origin']['messages']=[]
    assert not automatic_preferences(record)['choices']


@pytest.mark.parametrize('manual', [False, True])
def test_extracted_preference_reaches_review_and_snapshot_without_separate_checkbox(env, manual):
    w, _, a, _, _, s=env
    class MatchingModel(Extractor):
        def extract(self, context):
            output=super().extract(context)
            r=requirement();r['message_id']=context['messages'][-1]['message_id']
            output['requirements']=[r]
            return output
    w._agent_model=MatchingModel()
    s=w.send_agent_message(dict(request_id='extract', session_id=s['session_id'], expected_version=s['version'],
                                text='必须是不吸烟的护工'),a['id'])
    result=submit(w,a['id'],s)
    record=w.inspect('local-admin')['intake'][0]
    assert record['automatic_preferences']['choices'][0]['target']=='NON_SMOKER'
    setup(w)
    payload=approval(w, record)
    if manual:
        payload.update(verified_preferences=[], preferences_verified=True)
    w.review_intake(payload,'local-admin')
    task=w.inspect('local-admin')['snapshot']['tasks'][0]['fit_input']['task']
    hard=task['roles'][0]['hard_preferences']
    assert (not hard) if manual else hard[0]['targets']==['NON_SMOKER']
    assert task['matching_requirement_sources']['mode']==('MANUAL' if manual else 'AUTOMATIC')




def test_unmapped_hard_condition_requires_explicit_resolution(env):
    w, _, a, _, _, s = env
    w._agent_model = Extractor()
    s = w.send_agent_message(dict(request_id='extract', session_id=s['session_id'],
                                 expected_version=s['version'], text='必须会上海话'), a['id'])
    submit(w, a['id'], s)
    record = w.inspect('local-admin')['intake'][0]
    setup(w)
    payload = approval(w, record)
    from fit_model.engine import InputError
    with pytest.raises(InputError):
        w.review_intake(payload, 'local-admin')
    assert not w.inspect('local-admin')['snapshot']['tasks']
    payload.update(requirements_resolution='RESOLVED', language_requirements=['上海话'])
    w.review_intake(payload, 'local-admin')
    task = w.inspect('local-admin')['snapshot']['tasks'][0]['fit_input']['task']
    assert task['roles'][0]['language_requirements'] == ['上海话']


def test_model_omission_surfaces_hard_clause_and_blocks_automatic_approval(env):
    from fit_model.engine import InputError

    workflow, _, family, _, _, session = env
    session = complete(workflow,family['id'],session)
    statement = '田老师排不到就另找。四川话沟通属于准入条件，必须是不吸烟的护工。'
    session = workflow.send_agent_message(dict(request_id='hard-condition',session_id=session['session_id'],
        expected_version=session['version'],text=statement),family['id'])
    assert session['requirements']==[] and session['model_outcome']=='NOT_CONFIGURED'
    submit(workflow,family['id'],session)
    record, = workflow.inspect('local-admin')['intake']
    assert '四川话沟通属于准入条件' in record['system_review']['unresolved_requirements']
    pending = record['automatic_preferences']['pending']
    assert pending[0]['source']['excerpt']=='四川话沟通属于准入条件'
    assert pending[0]['source']['message_id']==record['agent_origin']['messages'][-1]['message_id']
    setup(workflow)
    payload = dict(approval(workflow,record),review_mode='DECISION_ONLY')
    with pytest.raises(InputError,match='必要条件'):
        workflow.review_intake(payload,'local-admin')
    with pytest.raises(InputError,match='requirements_resolution_basis'):
        workflow.review_intake(dict(payload,requirements_resolution='RESOLVED'),'local-admin')
    assert not workflow.inspect('local-admin')['snapshot']['tasks']
    basis = '已和提交人核对，必须能用四川话沟通。'
    approved = workflow.review_intake(dict(payload,requirements_resolution='RESOLVED',
        requirements_resolution_basis=basis,language_requirements=['四川话'],preferences_verified=True,
        verified_preferences=[dict(dimension_id='SMOKING',target='NON_SMOKER',kind='HARD')]),'local-admin')
    assert approved['reviews'][-1]['requirements_resolution_basis']==basis
    task = workflow.inspect('local-admin')['snapshot']['tasks'][0]['fit_input']['task']
    assert task['roles'][0]['language_requirements']==['四川话']
    assert task['roles'][0]['hard_preferences'][0]['targets']==['NON_SMOKER']


def test_only_uncovered_hard_clauses_are_added_for_review():
    record = origin(requirement())
    record['agent_origin']['messages'][0]['text'] += '。性别不必须为女。还必须会四川话。'
    result = automatic_preferences(record)
    assert result['choices'][0]['target']=='NON_SMOKER'
    assert [item['value'] for item in result['pending']]==['还必须会四川话']


@pytest.mark.parametrize('statement,expected', [
    ('熊老师优先联系，若换人也行。护理员必须会说粤语。', ['熊老师优先联系']),
    ('老人会说英语，护理员必须会说上海话。胡老师优先联系，别人也可以。', ['胡老师优先联系']),
    ('工作人员须会上海话。尹师傅排在候选首位。', ['尹师傅排在候选首位']),
    ('不要让熊老师优先联系。', []),
    ('尹师傅优先考虑，但这次不要尹师傅。', []),
])
def test_named_preference_fallback_retains_unverified_source(statement, expected):
    record = dict(agent_origin=dict(messages=[dict(message_id='m1',role='USER',text=statement)]))
    result = automatic_preferences(record)
    soft = [r for r in result['pending'] if r['kind']=='SOFT']
    assert [r['value'] for r in soft] == expected and not result['choices']
    assert all(r['source']==dict(kind='USER_INPUT',message_id='m1',excerpt=r['value']) for r in soft)
    assert all(r['evidence_status']=='UNVERIFIED' and 'worker_id' not in r for r in soft)
    if '必须' in statement:
        assert any(item['kind']=='HARD' and '必须会说' in item['value'] for item in result['pending'])


def test_model_omission_surfaces_soft_name_without_selecting_worker(env):
    workflow, _, family, _, _, session = env
    session = complete(workflow,family['id'],session)
    statement = '熊老师优先考虑，排不到可以另找。'
    session = workflow.send_agent_message(dict(request_id='soft-name',session_id=session['session_id'],
        expected_version=session['version'],text=statement),family['id'])
    assert session['model_outcome']=='NOT_CONFIGURED'
    submit(workflow,family['id'],session)
    record, = workflow.inspect('local-admin')['intake']
    soft, = record['automatic_preferences']['pending']
    assert soft['kind']=='SOFT' and soft['source']['excerpt']=='熊老师优先考虑'
    assert not record['system_review']['unresolved_requirements']
    setup(workflow)
    workflow.review_intake(approval(workflow,record), 'local-admin')
    task = workflow.inspect('local-admin')['snapshot']['tasks'][0]['fit_input']['task']
    assert 'preferred_worker_id' not in task and 'required_worker_id' not in task


@pytest.mark.parametrize('candidate', ['聊天','聊天陪伴'])
def test_review_checks_when_model_rewrites_a_service_item(env,candidate):
    from fit_model.engine import InputError

    workflow, _, family, _, _, session = env
    session = complete(workflow,family['id'],session)
    session = workflow.save_agent_draft(dict(request_id='companionship-category',
        session_id=session['session_id'],expected_version=session['version'],
        fields=dict(service_type='COMPANIONSHIP')),family['id'])

    class ItemsModel(Extractor):
        def extract(self, context):
            message = context['messages'][-1]
            return dict(fields=[dict(field='items',value=[candidate],message_id=message['message_id'],excerpt='聊天')])

    workflow._agent_model = ItemsModel()
    session = workflow.send_agent_message(dict(request_id='service-items',session_id=session['session_id'],
        expected_version=session['version'],text='请帮忙聊天。'),family['id'])
    assert session['fields']['items']==[candidate]
    submit(workflow,family['id'],session)
    record, = workflow.inspect('local-admin')['intake']
    setup(workflow)
    payload = dict(approval(workflow,record),review_mode='DECISION_ONLY')
    payload.pop('verified_items')
    if candidate!='聊天':
        assert record['system_review']['item_review']==dict(items=[candidate],excerpt='聊天')
        with pytest.raises(InputError,match='item_review_basis'):
            workflow.review_intake(payload,'local-admin')
        assert not workflow.inspect('local-admin')['snapshot']['tasks']
        payload.update(verified_items=['聊天'],item_review_basis='向提交人核对了具体服务项目。')
    else:
        assert record['system_review']['item_review'] is None
    approved = workflow.review_intake(payload,'local-admin')
    task = workflow.inspect('local-admin')['snapshot']['tasks'][0]['fit_input']['task']
    assert task['items']==['聊天']
    assert approved['agent_origin']['fields']['items']==[candidate]
    assert approved['reviews'][-1].get('item_review_basis')==payload.get('item_review_basis')
