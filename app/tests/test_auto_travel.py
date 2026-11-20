from copy import deepcopy
from datetime import timedelta

import pytest

from fit_model.auto_travel import choose_location, precise_match
from fit_model.engine import InputError, timestamp
from fit_model.workflow import Workflow
from tests.map_fixtures import FakeMaps, ORIGIN, DESTINATION
from tests.test_intake import NOW, ADMIN, setup, worker_data, task_data, approve


def make_site(tmp_path,source='测试站',target='测试住所'):
    client=FakeMaps()
    w=Workflow(tmp_path/'auto.sqlite3',clock=lambda:timestamp(NOW),map_client=client)
    client.clock=w.now
    data=worker_data();data['base_location']=source
    worker=w.submit_intake(dict(request_id='worker',data=data),ADMIN,'WORKER')
    data=task_data();data['location']=target
    task=w.submit_intake(dict(request_id='task',data=data),ADMIN,'TASK')
    setup(w);approve(w,worker);approve(w,task)
    return w,client,task


def prepare(w,key='prepare',**changes):
    payload=dict(request_id=key,expected_revision=w.inspect(ADMIN)['revision'])
    payload.update(changes)
    return w.prepare_auto_travel(payload,ADMIN)


def manual(w,source='测试站',target='测试住所',minutes=20,both=False,key='manual'):
    return w.set_travel(dict(request_id=key,expected_revision=w.inspect(ADMIN)['revision'],**{'from':source,'to':target},minutes=minutes,both=both,evidence_ref='TEST-MANUAL',verified=True),ADMIN)


def test_schedule_automatically_resolves_routes_without_manual_adoption(tmp_path):
    w,client,_=make_site(tmp_path)
    assert w.plan(dict(request_id='raw-missing'),ADMIN)['assignments']==[]
    result=w.plan_with_travel(dict(request_id='automatic'),ADMIN)
    assert len(result['assignments'])==1
    assert result['travel_preparation']['calculated']==2
    state=w.inspect(ADMIN)
    assert state['snapshot']['travel']['测试站']['测试住所']==3
    assert state['snapshot']['travel']['测试住所']['测试站']==6
    evidence=state['snapshot']['travel_evidence'][-1]
    assert evidence['method']=='MAP_AUTO' and evidence['calculated_by']=='SYSTEM'
    assert 'confirmed_by' not in evidence and evidence['verification']=='AUTOMATIC_ESTIMATE'
    assert len([c for c in client.calls if c[0]=='search'])==2
    assert len([c for c in client.calls if c[0]=='table'])==1
    assert state['proposals'][-1]['result']['travel_preparation']['calculated']==2


def test_repeated_schedule_reuses_routes_without_external_queries_or_revision_change(tmp_path):
    w,client,_=make_site(tmp_path)
    first=w.plan_with_travel(dict(request_id='first'),ADMIN)
    revision=w.inspect(ADMIN)['revision'];calls=deepcopy(client.calls)
    second=w.plan_with_travel(dict(request_id='second'),ADMIN)
    assert second['travel_preparation']['calculated']==0 and second['travel_preparation']['reused']==2
    assert client.calls==calls and w.inspect(ADMIN)['revision']==revision
    restored=Workflow(w.path,clock=lambda:timestamp(NOW),map_client=FakeMaps())
    restored.plan_with_travel(dict(request_id='restarted'),ADMIN)
    assert restored._map_client.calls==[]


def test_manual_commutes_are_preserved_including_reverse(tmp_path):
    w,client,_=make_site(tmp_path)
    manual(w,both=True)
    result=w.plan_with_travel(dict(request_id='schedule'),ADMIN)
    assert result['travel_preparation']['calculated']==0 and result['travel_preparation']['reused']==2
    assert client.calls==[]
    assert w.inspect(ADMIN)['snapshot']['travel']=={'测试站':{'测试住所':20},'测试住所':{'测试站':20}}


def test_only_missing_direction_is_added(tmp_path):
    w,client,_=make_site(tmp_path)
    manual(w,minutes=17)
    report=prepare(w)
    assert report['calculated']==1
    saved=w.inspect(ADMIN)['snapshot']['travel']
    assert saved['测试站']['测试住所']==17 and saved['测试住所']['测试站']==6


def test_ambiguous_location_is_not_guessed_and_user_can_correct_it_once(tmp_path):
    w,client,_=make_site(tmp_path,source='模糊地址')
    result=w.plan_with_travel(dict(request_id='ambiguous'),ADMIN)
    assert result['assignments']==[]
    issues=result['travel_preparation']['issues']
    assert any(i.get('location')=='模糊地址' and '多个不同位置' in i['reason'] for i in issues)
    assert '模糊地址' not in w.inspect(ADMIN)['snapshot'].get('map_locations',{})
    w.save_map_location(dict(request_id='correct',expected_revision=w.inspect(ADMIN)['revision'],location='模糊地址',point=ORIGIN,confirmed=True),ADMIN)
    client.calls.clear()
    result=w.plan_with_travel(dict(request_id='corrected'),ADMIN)
    assert len(result['assignments'])==1
    assert not any(c[0]=='search' and c[1]=='模糊地址' for c in client.calls)


def test_unavailable_geocoding_stops_further_network_requests_and_keeps_missing_unknown(tmp_path):
    w,client,_=make_site(tmp_path,source='服务不可用')
    result=w.plan_with_travel(dict(request_id='offline'),ADMIN)
    assert result['assignments']==[] and result['travel_preparation']['status']=='NEEDS_ATTENTION'
    assert len([c for c in client.calls if c[0]=='search'])==1
    assert w.inspect(ADMIN)['snapshot']['travel']=={}


def test_mode_change_refreshes_automatic_routes_without_regeocoding(tmp_path):
    w,client,_=make_site(tmp_path)
    prepare(w);client.calls.clear()
    report=prepare(w,key='walking',mode='walking')
    assert report['calculated']==2 and not any(c[0]=='search' for c in client.calls)
    state=w.inspect(ADMIN)['snapshot']
    assert state['travel']['测试站']['测试住所']==7 and state['travel']['测试住所']['测试站']==16
    assert state['map_settings']['mode']=='walking'


def test_old_automatic_routes_are_refreshed_after_one_day(tmp_path):
    w,client,_=make_site(tmp_path)
    prepare(w)
    w.clock=lambda:timestamp(NOW)+timedelta(days=1)
    report=prepare(w,key='next-day')
    assert report['calculated']==2


def test_location_correction_invalidates_only_automatic_routes(tmp_path):
    w,client,_=make_site(tmp_path)
    prepare(w)
    manual(w,minutes=30)
    w.save_map_location(dict(request_id='correct',expected_revision=w.inspect(ADMIN)['revision'],location='测试站',point={'lon':121.401,'lat':31.001},confirmed=True),ADMIN)
    state=w.inspect(ADMIN)['snapshot']
    assert state['travel']['测试站']['测试住所']==30
    assert '测试站' not in state['travel'].get('测试住所',{})
    report=prepare(w,key='after-correction')
    assert report['calculated']==1 and w.inspect(ADMIN)['snapshot']['travel']['测试站']['测试住所']==30


def test_concurrent_edit_rejects_stale_network_result(tmp_path):
    w,client,_=make_site(tmp_path)
    original=client.table
    def concurrent(*args):
        result=original(*args)
        manual(w,minutes=44,both=True,key='concurrent')
        return result
    client.table=concurrent
    with pytest.raises(InputError,match='计算期间站点资料已变更'):prepare(w)
    state=w.inspect(ADMIN)['snapshot']
    assert state['travel']['测试站']['测试住所']==44
    assert not state.get('map_locations')


def test_transfers_between_two_tasks_are_prepared_together(tmp_path):
    w,client,_=make_site(tmp_path)
    data=task_data();data.update(location='第二住所',start='2026-10-28T11:00:00+08:00',end='2026-10-28T12:00:00+08:00')
    second=w.submit_intake(dict(request_id='second-task',data=data),ADMIN,'TASK');approve(w,second)
    result=w.plan_with_travel(dict(request_id='two-tasks'),ADMIN)
    assert len(result['assignments'])==2
    travel=w.inspect(ADMIN)['snapshot']['travel']
    assert '第二住所' in travel['测试住所'] and '测试住所' in travel['第二住所']
    assert len([c for c in client.calls if c[0]=='table'])==1


@pytest.mark.parametrize('query,candidate',[
    ('上海市闵行区东川路800号',{'address':{'street':'东川路','housenumber':'800','city':'上海市','osm_value':'building'}}),
    ('测试护理站',{'address':{'name':'测试护理站','osm_value':'building'}}),
])
def test_precise_address_matching(query,candidate):
    assert precise_match(query,candidate)


@pytest.mark.parametrize('query,candidate',[
    ('上海市闵行区东川路800号',{'address':{'street':'东川路','housenumber':'8001','city':'上海市'}}),
    ('东川路800号',{'address':{'street':'东川路','housenumber':'800','city':'另一个城市'}}),
    ('上海市',{'address':{'name':'上海市','osm_value':'city'}}),
    ('校区西69楼',{'address':{'name':'校区','osm_value':'university'}}),
])
def test_broad_or_inexact_matches_need_correction(query,candidate):
    assert not precise_match(query,candidate)


def test_no_exact_geocoder_result_is_not_accepted_as_first_result():
    candidate=dict(lon=121,lat=31,label='附近学校',address={'name':'附近学校'})
    point,issue=choose_location('西69楼',[candidate])
    assert point is None and issue


def test_invalid_replan_scope_does_not_query_maps(tmp_path):
    w,client,_=make_site(tmp_path)
    with pytest.raises(InputError):prepare(w,replace_assignment_ids=['missing-assignment'])
    assert client.calls==[]

