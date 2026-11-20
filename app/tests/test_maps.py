from copy import deepcopy
from io import BytesIO
import json
import sqlite3
from urllib.error import HTTPError, URLError

import pytest

from fit_model import maps
from fit_model.engine import InputError, timestamp
from fit_model.maps import MapClient, MapError, coordinate
from fit_model.workflow import Workflow, WorkflowError
from tests.map_fixtures import FakeMaps, ORIGIN, DESTINATION
from tests.test_intake import setup, submit, approve, NOW, ADMIN


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    ticks=iter(range(100,10000,2))
    monkeypatch.setattr(maps.time,'monotonic',lambda:next(ticks))
    monkeypatch.setattr(maps,'_last_request',0)


def mock_json(monkeypatch,data):
    requests=[]
    def open_request(request,timeout):
        requests.append(request)
        return BytesIO(json.dumps(data).encode())
    monkeypatch.setattr(maps,'urlopen',open_request)
    return requests


def route_data(**changes):
    route=dict(duration=120.1,distance=750.3,geometry={'type':'LineString','coordinates':[[121.4,31.0],[121.41,31.01]]})
    route.update(changes)
    return dict(code='Ok',routes=[route],waypoints=[{'distance':3.2},{'distance':4.1}])


def test_search_is_explicit_cached_and_identifies_application(tmp_path,monkeypatch):
    packet={'features':[{'geometry':{'coordinates':[121.4,31.0]},'properties':{'name':'测试地标','city':'测试城市','osm_type':'W','osm_id':123}}]}
    requests=mock_json(monkeypatch,packet)
    client=MapClient(tmp_path/'maps.sqlite3')
    first=client.search('测试地标',ORIGIN)
    again=MapClient(client.path).search('测试地标',ORIGIN)
    assert len(requests)==1 and first['cached'] is False and again['cached'] is True
    assert first['fetched_at']==again['fetched_at']
    assert 'AnhuCareScheduling/' in requests[0].headers['User-agent']
    assert 'q=' in requests[0].full_url and 'lat=31.0' in requests[0].full_url
    assert first['results'][0]['lon']==121.4 and first['results'][0]['label']=='测试地标 · 测试城市'


def test_empty_search_is_cached_and_invalid_features_are_skipped(tmp_path,monkeypatch):
    requests=mock_json(monkeypatch,{'features':[None,{'geometry':{},'properties':{}},{'geometry':{'coordinates':[500,90]},'properties':{}}]})
    client=MapClient(tmp_path/'maps.sqlite3')
    assert client.search('missing')['results']==[]
    assert client.search('missing')['cached'] is True and len(requests)==1


@pytest.mark.parametrize('mode,profile',[('walking','routed-foot/route/v1/walking'),('cycling','routed-bike/route/v1/cycling'),('driving','routed-car/route/v1/driving')])
def test_real_mode_endpoint_minutes_round_up_and_cache(tmp_path,monkeypatch,mode,profile):
    requests=mock_json(monkeypatch,route_data())
    client=MapClient(tmp_path/'maps.sqlite3')
    result=client.route(ORIGIN,DESTINATION,mode)
    assert profile in requests[0].full_url and result['minutes']==3 and result['distance_meters']==750.3
    assert client.route(ORIGIN,DESTINATION,mode)['cached'] is True
    assert len(requests)==1
    assert '121.4,31.0;121.41,31.01' in requests[0].full_url
    client.route(DESTINATION,ORIGIN,mode)
    assert len(requests)==2


def test_cache_expiry_and_global_one_request_per_second(tmp_path,monkeypatch):
    requests=mock_json(monkeypatch,route_data())
    client=MapClient(tmp_path/'maps.sqlite3')
    ticks=iter([100.0,100.0,100.1,101.1,102.2,102.2])
    sleeps=[]
    monkeypatch.setattr(maps.time,'monotonic',lambda:next(ticks))
    monkeypatch.setattr(maps.time,'sleep',sleeps.append)
    client.route(ORIGIN,DESTINATION,'cycling')
    client.route(DESTINATION,ORIGIN,'cycling')
    assert sleeps==pytest.approx([1.0])
    with sqlite3.connect(client.path) as db:db.execute('UPDATE map_cache SET created_at=0')
    assert client.route(ORIGIN,DESTINATION,'cycling')['cached'] is False
    assert len(requests)==3


@pytest.mark.parametrize('point',[None,{}, {'lon':True,'lat':31},{'lon':181,'lat':31},{'lon':121,'lat':91},{'lon':float('nan'),'lat':31},{'lon':'121','lat':31}])
def test_invalid_coordinates_cannot_reach_network(point):
    with pytest.raises(InputError):coordinate(point)


@pytest.mark.parametrize('change,code',[
    ({'duration':float('nan')},'MAP_RESPONSE_INVALID'),
    ({'duration':-1},'MAP_RESPONSE_INVALID'),
    ({'distance':'unknown'},'MAP_RESPONSE_INVALID'),
    ({'geometry':None},'MAP_RESPONSE_INVALID'),
    ({'geometry':{'type':'LineString','coordinates':[[0,0],[999,0]]}},'MAP_RESPONSE_INVALID'),
    ({'duration':86401},'MAP_ROUTE_TOO_LONG'),
])
def test_invalid_provider_routes_never_become_minutes(tmp_path,monkeypatch,change,code):
    mock_json(monkeypatch,route_data(**change))
    with pytest.raises(MapError) as error:MapClient(tmp_path/'maps.sqlite3').route(ORIGIN,DESTINATION,'cycling')
    assert error.value.code==code


@pytest.mark.parametrize('packet,code',[(dict(code='NoRoute',routes=[]),'MAP_NO_ROUTE'),(dict(code='Ok',routes=[None]),'MAP_RESPONSE_INVALID'),({**route_data(),'waypoints':[{'distance':251},{'distance':0}]},'MAP_POINT_TOO_FAR')])
def test_missing_or_distant_roads_are_explained(tmp_path,monkeypatch,packet,code):
    mock_json(monkeypatch,packet)
    with pytest.raises(MapError) as error:MapClient(tmp_path/'maps.sqlite3').route(ORIGIN,DESTINATION,'cycling')
    assert error.value.code==code


@pytest.mark.parametrize('exception,code',[(URLError('offline'),'MAP_UNAVAILABLE'),(HTTPError('https://example.test',429,'limit',{},None),'MAP_RATE_LIMITED')])
def test_network_failures_do_not_fabricate_a_route(tmp_path,monkeypatch,exception,code):
    def fail(*args,**kwargs):raise exception
    monkeypatch.setattr(maps,'urlopen',fail)
    with pytest.raises(MapError) as error:MapClient(tmp_path/'maps.sqlite3').route(ORIGIN,DESTINATION,'cycling')
    assert error.value.code==code


def test_switchable_self_hosted_endpoints_are_config_only(tmp_path,monkeypatch):
    monkeypatch.setenv('CARE_PHOTON_URL','http://127.0.0.1:2322')
    monkeypatch.setenv('CARE_OSRM_CYCLING_URL','http://localhost:5000')
    client=MapClient(tmp_path/'maps.sqlite3')
    assert client.geocoder_url=='http://127.0.0.1:2322' and client.route_urls['cycling']=='http://localhost:5000'
    with pytest.raises(MapError):MapClient(tmp_path/'other.sqlite3',geocoder_url='http://public.example')


@pytest.fixture
def site(tmp_path):
    client=FakeMaps()
    workflow=Workflow(tmp_path/'site.sqlite3',clock=lambda:timestamp(NOW),map_client=client)
    worker=submit(workflow);task=submit(workflow,'TASK','task');setup(workflow);approve(workflow,worker);approve(workflow,task)
    return workflow,client


def preview(w,**changes):
    payload=dict(expected_revision=w.inspect(ADMIN)['revision'],**{'from':'测试站','to':'测试住所'},origin=ORIGIN,destination=DESTINATION,mode='cycling',roundtrip=True)
    payload.update(changes)
    return w.estimate_travel(payload,ADMIN)


def adoption(w,estimate,**changes):
    payload=dict(request_id='adopt-map',expected_revision=w.inspect(ADMIN)['revision'],estimate_id=estimate['estimate_id'],verified=True)
    payload.update(changes)
    return payload


def test_preview_does_not_change_scheduling_until_adopted_and_survives_restart(site):
    w,client=site
    before=w.inspect(ADMIN)
    estimate=preview(w)
    assert [r['minutes'] for r in estimate['routes']]==[3,6]
    assert w.inspect(ADMIN)['snapshot']==before['snapshot']
    assert w.plan(dict(request_id='without-map'),ADMIN)['assignments']==[]
    payload=adoption(w,estimate)
    result=w.apply_map_travel(payload,ADMIN)
    assert w.apply_map_travel(payload,ADMIN)==result
    restored=Workflow(w.path,clock=lambda:timestamp(NOW)).inspect(ADMIN)
    assert restored['snapshot']['travel']['测试站']['测试住所']==3
    assert restored['snapshot']['travel']['测试住所']['测试站']==6
    assert restored['snapshot']['map_locations']['测试站']==ORIGIN
    evidence=restored['snapshot']['travel_evidence'][-1]
    assert evidence['provider']=='OSRM' and evidence['method']=='MAP_ESTIMATE' and evidence['mode']=='cycling'
    assert evidence['evidence_ref']==estimate['estimate_id']
    assert len(w.plan(dict(request_id='with-map'),ADMIN)['assignments'])==1


def test_one_way_query_and_untrusted_client_minutes_are_ignored(site):
    w,client=site
    estimate=preview(w,roundtrip=False)
    w.apply_map_travel(adoption(w,estimate,minutes=0,provider='fake'),ADMIN)
    travel=w.inspect(ADMIN)['snapshot']['travel']
    assert travel['测试站']['测试住所']==3 and '测试住所' not in travel
    assert len([c for c in client.calls if c[0]=='route'])==1


@pytest.mark.parametrize('change',[{'verified':False},{'estimate_id':'made-up'}])
def test_adoption_requires_attestation_and_server_owned_estimate(site,change):
    w,_=site;estimate=preview(w)
    with pytest.raises(InputError):w.apply_map_travel(adoption(w,estimate,**change),ADMIN)
    assert w.inspect(ADMIN)['snapshot']['travel']=={}


def test_stale_revision_and_expired_map_estimate_cannot_be_adopted(site):
    w,_=site;estimate=preview(w)
    w.set_travel(dict(request_id='manual',expected_revision=w.inspect(ADMIN)['revision'],**{'from':'测试站','to':'测试住所'},minutes=20,both=True,evidence_ref='manual-check',verified=True),ADMIN)
    with pytest.raises(InputError,match='站点资料已变更'):w.apply_map_travel(adoption(w,estimate),ADMIN)
    latest=preview(w)
    w.clock=lambda:timestamp('2026-10-29T08:00:00+08:00')
    with pytest.raises(InputError,match='超过 24 小时'):w.apply_map_travel(adoption(w,latest),ADMIN)
    assert w.inspect(ADMIN)['snapshot']['travel']['测试站']['测试住所']==20


def test_query_failure_preserves_manual_travel_and_role_permission(site):
    w,client=site
    with pytest.raises(WorkflowError):w.search_map({'query':'测试站'},'unknown-user')
    before=deepcopy(w.inspect(ADMIN)['snapshot'])
    def fail(*args):raise MapError('MAP_UNAVAILABLE','offline')
    client.route=fail
    with pytest.raises(MapError):preview(w)
    assert w.inspect(ADMIN)['snapshot']==before

def table_data():
    return dict(code='Ok',durations=[[0,61],[121,0]],distances=[[0,100],[150,0]],
                sources=[{'distance':0},{'distance':0}],destinations=[{'distance':0},{'distance':0}])


def test_table_batches_both_directions_and_does_not_use_straight_line_fallback(tmp_path,monkeypatch):
    requests=mock_json(monkeypatch,table_data())
    client=MapClient(tmp_path/'table.sqlite3')
    result=client.table({'A':ORIGIN,'B':DESTINATION},[('A','B'),('B','A')],'cycling')
    assert [r['minutes'] for r in result['routes']]==[2,3]
    assert len(requests)==1 and '/table/v1/cycling/' in requests[0].full_url and 'fallback_speed' not in requests[0].full_url
    assert client.table({'A':ORIGIN,'B':DESTINATION},[('A','B'),('B','A')],'cycling')['cached'] is True
    assert len(requests)==1


def test_table_keeps_unreachable_direction_unknown(tmp_path,monkeypatch):
    packet=table_data();packet['durations'][1][0]=None;packet['distances'][1][0]=None
    mock_json(monkeypatch,packet)
    result=MapClient(tmp_path/'table.sqlite3').table({'A':ORIGIN,'B':DESTINATION},[('A','B'),('B','A')],'cycling')
    assert len(result['routes'])==1 and result['routes'][0]['target']=='B'
    assert result['issues'][0]['code']=='MAP_NO_ROUTE'


def test_table_far_road_snap_is_not_used(tmp_path,monkeypatch):
    packet=table_data();packet['sources'][0]['distance']=251
    mock_json(monkeypatch,packet)
    result=MapClient(tmp_path/'table.sqlite3').table({'A':ORIGIN,'B':DESTINATION},[('A','B'),('B','A')],'walking')
    assert len(result['routes'])==1 and result['routes'][0]['source']=='B'
    assert result['issues'][0]['code']=='MAP_POINT_TOO_FAR'


