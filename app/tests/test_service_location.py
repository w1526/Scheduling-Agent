import json
from types import SimpleNamespace

import pytest

from fit_model.matching.engine import InputError, timestamp
from fit_model.travel.location_points import confirmed_point
from fit_model.workflow import Workflow


ADMIN = 'local-admin'
NOW = '2026-11-25T15:00:00+08:00'
BASE = '示例护理站'
ADDRESS = '示例大学明湖校区图文楼'
ALIAS = '明湖校区图文楼东入口'
POINT = dict(lon=121.42, lat=31.01)


class MapStub:
    # 初始化地图替身的调用记录。创建 MapStub 实例时调用。
    def __init__(self):
        self.queries = []
        self.matrices = []

    # 返回可控的地点搜索结果。供 service_location_options 等地点查询路径在测试中使用。
    def search(self, query, bias=None):
        self.queries.append(query)
        results = [] if query != '图文楼' else [
            dict(**POINT,label='图文楼 · 明湖校区',address=dict(osm_key='building',osm_value='university')),
            dict(lon=121.421,lat=31.011,label='图文楼 · 公交站',address=dict(osm_key='highway',osm_value='bus_stop')),
        ]
        return dict(results=results)

    # 返回测试地点对的通勤时间。供 prepare_travel 在测试中批量查询通勤时间。
    def table(self, points, pairs, mode):
        self.matrices.append((dict(points), pairs, mode))
        return dict(routes=[
            dict(source=source,target=target,mode=mode,minutes=15,provider='OSRM',
                 origin=points[source],destination=points[target],fetched_at=NOW)
            for source,target in pairs
        ],issues=[])


# 准备带地图替身和基础地点的测试站点。由 pytest 在请求 site 夹具的用例运行前调用。
@pytest.fixture
def site(tmp_path):
    pytest.importorskip('ortools.sat.python.cp_model')
    maps = MapStub()
    # 供 Workflow.now 读取固定的测试时刻。
    workflow = Workflow(tmp_path/'locations.sqlite3',clock=lambda:timestamp(NOW),map_client=maps,agent_model=object())
    workflow.setup_intake(dict(request_id='setup', verified=True, evidence_ref='规则', site_id='test',
        rules_version='1', grid_minutes=15, buffer_minutes=5, rest_minutes=30,
        max_continuous_minutes=360, travel_counts_as_work=False),ADMIN)
    worker = workflow.submit_intake(dict(request_id='worker', data=dict(name='测试护工', phone='13800138000',
        base_location=BASE, skills=['COMPANIONSHIP'], gender='不便透露', address_type='HOME',
        experience_years=1, languages=['上海话'], personality='沉稳', habits='无',
        availability=[dict(start=NOW,end='2026-11-25T20:00:00+08:00')],declaration=True)),ADMIN,'WORKER')
    workflow.review_intake(dict(request_id='approve-worker',decision='APPROVE',expected_revision=1,
        submission_id=worker['submission_id'], expected_version=worker['version'], evidence_ref='核实档案',
        identity_verified=True, details_verified=True, qualification_verified=True, ledger_verified=True,
        daily_limit_minutes=360, weekly_limit_minutes=2400),ADMIN)
    workflow.save_map_location(dict(request_id='base-point',expected_revision=2,location=BASE,
        confirmed=True,point=dict(lon=121.4,lat=31.0)),ADMIN)
    return workflow,maps


# 按指定地址及所选位置提交测试任务。供 test_verified_entrance_and_alias_are_used_by_automatic_scheduling、test_approval_rejects_point_selected_for_different_address 调用。
def submit(workflow, actor, address, request_id, selection=None):
    return workflow.submit_intake(dict(request_id=request_id,data=dict(elder_name='测试老人',
        contact_name='测试联系人',phone='13800138000',submitted_by='SELF',service_type='COMPANIONSHIP',
        location=address,location_selection=selection,items=['陪我散步'],skill_matching=True,
        language_requirements=['上海话'],start='2026-11-25T16:00:00+08:00',
        end='2026-11-25T19:00:00+08:00',duration_minutes=60,declaration=True)),actor,'TASK')


# 审核任务并读取对应快照记录。供 test_verified_entrance_and_alias_are_used_by_automatic_scheduling、test_approval_rejects_point_selected_for_different_address 调用。
def approve(workflow, record, request_id, **fields):
    with workflow.connect() as db:
        revision,_=workflow.state(db)
    return workflow.review_intake(dict(request_id=request_id,decision='APPROVE',
        review_mode='DECISION_ONLY',expected_revision=revision,expected_version=record['version'],
        submission_id=record['submission_id'],**fields),ADMIN)


# 验证已核实的入口和别名被自动排班采用。由 pytest 收集并执行，使用 site 夹具。
def test_verified_entrance_and_alias_are_used_by_automatic_scheduling(site):
    workflow,maps=site
    family=workflow.create_account(dict(username='test-family',password='test-password1'), 'FAMILY')['id']
    other=workflow.create_account(dict(username='another-family',password='test-password1'), 'FAMILY')['id']
    options=workflow.service_location_options(dict(address=ADDRESS),family)
    assert maps.queries==[ADDRESS,'图文楼']
    assert [p['address']['osm_key'] for p in options['results']]==['building','highway']
    selected=dict(address=ADDRESS,point=POINT,label=options['results'][0]['label'],confirmed=True)
    draft=submit(workflow,family,ADDRESS,'first',selected)
    with workflow.connect() as db:
        assert confirmed_point(workflow.state(db)[1],ADDRESS) is None
    first=approve(workflow,draft,'approve-first')
    assert first['automation']['status']=='PROPOSED'
    assert len(maps.matrices)==1
    assert maps.matrices[0][0][ADDRESS]==POINT
    saved,=workflow.service_location_options(dict(saved_only=True),family)['saved']
    assert saved['label']==ADDRESS and saved['point']==POINT
    assert workflow.service_location_options(dict(saved_only=True),other)['saved']==[]
    alias=submit(workflow,family,ALIAS,'second',dict(saved,address=ALIAS,confirmed=True))
    second=approve(workflow,alias,'approve-second')
    assert second['automation']['status']=='PROPOSED'
    assert len(maps.matrices)==1
    with workflow.connect() as db:
        snapshot=workflow.state(db)[1]
        assert confirmed_point(snapshot,ALIAS)==POINT
        result=json.loads(db.execute('SELECT result FROM proposals WHERE id=?',(second['automation']['proposal_id'],)).fetchone()[0])
    assert any(a['task_id']==second['entity_id'] and a['location']==ALIAS for a in result['assignments'])
    assert any(c['code']=='CURRENT_POSITION_TRAVEL' and c['status']=='PASS' and c['detail']['travel_minutes']==15
               for c in result['validation']['checks'])
    result=workflow.prepare_auto_travel(dict(request_id='walking-routes',mode='walking'),ADMIN)
    assert result['status']=='COMPLETE'
    assert len(maps.matrices)==2 and maps.matrices[-1][2]=='walking'


# 验证审核会拒绝其他地址所选的地图点。由 pytest 收集并执行，使用 site 夹具。
def test_approval_rejects_point_selected_for_different_address(site):
    workflow,_=site
    draft=submit(workflow,ADMIN,ADDRESS,'new')
    with pytest.raises(InputError,match='地址已修改'):
        approve(workflow,draft,'approve',location_selection=dict(address=ALIAS,point=POINT,confirmed=True))
    with workflow.connect() as db:
        assert confirmed_point(workflow.state(db)[1],ADDRESS) is None


# 验证审核员可纠正已审核地址并重试排班。由 pytest 收集并执行，使用 site 夹具。
def test_reviewer_can_fix_an_approved_address_and_retry(site):
    workflow,maps=site
    draft=submit(workflow,ADMIN,ADDRESS,'new')
    approved=approve(workflow,draft,'approve')
    assert approved['automation']['status']=='NO_SUGGESTION'
    with workflow.connect() as db:
        revision,_=workflow.state(db)
    workflow.confirm_reviewed_service_location(dict(request_id='confirm-point',expected_revision=revision,
        submission_id=approved['submission_id'],expected_version=approved['version'],
        location_selection=dict(address=ADDRESS,point=POINT,confirmed=True)),ADMIN)
    result=workflow.run_task_automation(dict(submission_id=approved['submission_id'],
        retry_version=approved['automation']['version']),ADMIN)
    assert result['automation']['status']=='PROPOSED'
    assert len(maps.matrices)==1
    assert maps.matrices[0][0][ADDRESS]==POINT


# 验证草稿仅保留与当前地址一致的地图点。由 pytest 收集并执行，使用 site 夹具。
def test_agent_draft_preserves_only_point_for_current_address(site):
    workflow,_=site
    # 供助手状态查询返回测试环境的模型说明。
    workflow._agent_model=SimpleNamespace(public_status=lambda:dict(configured=False,message='测试环境'))
    actor=workflow.create_account(dict(username='agent-family',password='test-password1'),'FAMILY')['id']
    profile=workflow.create_elder_profile(dict(request_id='profile',name='测试老人',submitted_by='SELF',
        contact_name='测试联系人',phone='13800138000',location=ADDRESS),actor)
    draft=workflow.create_agent_session(dict(request_id='session',elder_id=profile['elder_id']),actor)
    # 按指定字段保存助手草稿。供 test_agent_draft_preserves_only_point_for_current_address 调用。
    def save(draft, request_id, fields, **extra):
        return workflow.save_agent_draft(dict(request_id=request_id,session_id=draft['session_id'],
            expected_version=draft['version'],fields=fields,**extra),actor)
    point=dict(address=ADDRESS,point=POINT,confirmed=True)
    draft=save(draft,'pick',dict(service_type='COMPANIONSHIP',items=['陪我散步'],location=ADDRESS,
        start='2026-11-25T16:00:00+08:00',duration_minutes=60),location_selection=point)
    assert draft['location_selection']['point']==POINT
    draft=save(draft,'change-address',dict(location=ALIAS))
    assert 'location_selection' not in draft
    draft=save(draft,'pick-again',dict(location=ADDRESS),location_selection=point)
    result=workflow.submit_agent_request(dict(request_id='submit',session_id=draft['session_id'],
        expected_version=draft['version'],declaration=True),actor)
    with workflow.connect() as db:
        row=db.execute('SELECT body FROM intake_submissions WHERE id=?',(result['submission']['submission_id'],)).fetchone()
    assert json.loads(row['body'])['data']['location_selection']['point']==POINT
