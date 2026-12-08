"""Automatic commute preparation, restricted to actual scheduling locations."""
from datetime import timedelta
from itertools import combinations
import json
import math
import re
import unicodedata
from uuid import uuid4

from ..matching.engine import InputError, admission, canonical, timestamp
from .maps import MapError, coordinate
from ..planner.scheduling import activities, require
from .location_points import location_key


# 统一地点文本的比较形式。供 precise_match 调用。
def normalized(value):
    return ''.join(ch for ch in unicodedata.normalize('NFKC',str(value)).casefold() if ch.isalnum())


# 判断地图候选是否与地点精确吻合。供 choose_location 调用。
def precise_match(query,candidate):
    """Accept a precise name/address, never a mere first or nearby search result."""
    q=normalized(query)
    address=candidate.get('address',{})
    name=normalized(address.get('name',''))
    label=normalized(candidate.get('label',''))
    level=address.get('osm_value','')
    if level in ('city','town','village','suburb','district','county','state','country','street','road'):
        return False
    if q and (q==name or q==label):
        return True
    street,number=normalized(address.get('street','')),normalized(address.get('housenumber',''))
    # A numbered street match needs explicit locality support, not just proximity.
    number_match=bool(number and re.search(r'(?<!\d)'+re.escape(number)+r'(?!\d)',q))
    locality=any(normalized(address.get(key,'')) in q for key in ['city','district','state'] if address.get(key))
    return bool(street and street in q and number_match and locality)


# 从地图搜索结果中选择可用地点。供 prepare_travel 调用。
def choose_location(query,candidates):
    matches=[c for c in candidates if precise_match(query,c)]
    if not matches:
        return None,'地点没有精确匹配到具体地址或楼栋，请校正地图位置'
    # Duplicate OSM features for the same entrance may differ by a few metres.
    for left,right in combinations(matches,2):
        dy=(left['lat']-right['lat'])*111320
        dx=(left['lon']-right['lon'])*111320*math.cos(math.radians(left['lat']))
        if math.hypot(dx,dy)>25:
            return None,'存在多个不同位置的匹配地点，请选择正确地址'
    return matches[0],None


# 列出本次排班需要的有向通勤地点对。供 prepare_travel、_run_simulation 调用。
def required_pairs(snapshot,assignments,now,replace=()):
    """Include shift/position/ledger/locked-service legs and transfers per eligible worker."""
    assigned={a['task_id'] for a in assignments if a.get('status') in ('COMMITTED','IN_PROGRESS','PAUSED','COMPLETED') and a.get('assignment_id') not in replace}
    services={}
    for entry in snapshot['tasks']:
        if entry.get('closed'):continue
        task=entry['fit_input']['task']
        if task['task_id'] in assigned or timestamp(task['time_window']['end'])<=timestamp(now):
            continue
        eligible=set()
        for worker in entry['fit_input']['workers']:
            if any(admission(worker,task,role,timestamp(now))[0] in ('INDEPENDENT','SUPERVISED') for role in task['roles']):
                eligible.add(worker['worker_id'])
        for wid,worker in snapshot['workers'].items():
            if any(grant.get('task_id')==task['task_id'] and grant.get('eligible') is True for grant in worker.get('supervision_grants',[])):
                eligible.add(wid)
        for wid in eligible:services.setdefault(wid,set()).add(task['location'])
    pairs=set()
    for wid,targets in services.items():
        worker=snapshot['workers'][wid];locations=set(targets)
        for window in worker['availability']:
            if timestamp(window['end'])>timestamp(now):
                locations.update([window['start_location'],window['end_location']])
        position=worker.get('dispatch_state')
        if position:locations.add(position.get('destination') if position['status']=='IN_TRANSIT' else position['location'])
        locations.update(a['location'] for a in worker.get('ledger',[]))
        for assignment in assignments:
            if any(a['worker_id']==wid for a in activities(assignment)):locations.add(assignment['location'])
        locations.discard(None)
        for source in locations:
            for target in locations:
                origin,destination=location_key(snapshot,source),location_key(snapshot,target)
                if origin!=destination:
                    pairs.add((source,target) if target in snapshot['travel'].get(source,{}) else (origin,destination))
    return pairs


# 解析地点并补算排班需要的通勤时间。供 prepare_auto_travel 调用。
def prepare_travel(workflow,payload,actor,progress=None):
    workflow.allow(actor,'travel_auto')
    require(isinstance(payload,dict),'自动通勤参数格式无效')
    require(isinstance(payload.get('request_id'),str) and payload['request_id'].strip(),'自动通勤请求编号无效')
    # 向调用方报告当前通勤准备进度。供 prepare_travel 调用。
    def report_progress(message,done=0,total=0):
        if progress:progress(dict(message=message,done=done,total=total))
    with workflow.connect() as db:
        workflow.check_active_release(db)
        revision,snapshot=workflow.state(db)
        if 'expected_revision' in payload:require(payload['expected_revision']==revision,'站点资料已更新，请刷新后重新生成')
        assignments=[dict(json.loads(row['body']),status=row['status']) for row in db.execute('SELECT * FROM assignments')]
    mode=payload.get('mode',snapshot.get('map_settings',{}).get('mode','cycling'))
    require(mode in ('walking','cycling','driving'),'请选择步行、骑行或驾车')
    replace=payload.get('replace_assignment_ids',[])
    require(isinstance(replace,list) and all(isinstance(a,str) for a in replace),'重排范围格式无效')
    for aid in replace:
        record=next((a for a in assignments if a.get('assignment_id')==aid),None)
        require(record is not None and record['status']=='COMMITTED' and timestamp(record['start'])>timestamp(workflow.now()),'只能重排尚未开始的正式安排')
    pairs=required_pairs(snapshot,assignments,workflow.now(),replace)
    latest={}
    for evidence in snapshot.get('travel_evidence',[]):
        latest[(evidence['source'],evidence['target'])]=evidence
        if evidence.get('both'):latest[(evidence['target'],evidence['source'])]=evidence
    missing=[];stale=[]
    for source,target in sorted(pairs):
        existing=snapshot['travel'].get(source,{}).get(target)
        evidence=latest.get((source,target),{})
        # Also repair stale derived routes saved before point invalidation was
        # fixed, or coordinates edited through the structured snapshot tool.
        moved=evidence.get('method') in ('MAP_AUTO','MAP_ESTIMATE') and any(
            snapshot.get('map_locations',{}).get(location_key(snapshot,evidence.get(endpoint))) is not None and
            snapshot['map_locations'][location_key(snapshot,evidence[endpoint])]!=evidence.get(axis)
            for endpoint,axis in (('source','origin'),('target','destination')))
        expired=False
        if evidence.get('method')=='MAP_AUTO':
            try:expired=timestamp(workflow.now())-timestamp(evidence['fetched_at'])>=timedelta(days=1)
            except (KeyError,ValueError):expired=True
        wrong_mode=evidence.get('method') in ('MAP_AUTO','MAP_ESTIMATE') and evidence.get('mode')!=mode
        if existing is None or moved or wrong_mode or expired:
            missing.append((source,target))
        if existing is not None and (moved or wrong_mode):
            stale.append((source,target))
    report=dict(run_id='AUTO-'+uuid4().hex,mode=mode,created_at=workflow.now(),calculated=0,reused=len(pairs)-len(missing),resolved_locations=0,issues=[],required_routes=len(pairs))
    points={};resolved={};new_locations={};routes=[]
    names=sorted({name for pair in missing for name in pair})
    # One matrix request handles up to 64 sites. Avoid large public geocoding runs.
    if len(names)>64:
        report['issues'].append(dict(kind='SERVICE',code='MAP_TOO_MANY_POINTS',reason='本次地点较多，请分批处理或切换自建地图服务'))
        names=[]
    unavailable=None
    for index,name in enumerate(names):
        report_progress('正在自动定位地点（'+str(index+1)+'/'+str(len(names))+'）：'+name,index,len(names))
        stored=snapshot.get('map_locations',{}).get(location_key(snapshot,name))
        if stored is not None:
            try:points[name]=coordinate(stored);continue
            except InputError:
                report['issues'].append(dict(kind='LOCATION',location=name,reason='已有地图坐标无效，请重新校正'))
                continue
        if unavailable:
            report['issues'].append(dict(kind='LOCATION',location=name,reason=unavailable,code='MAP_UNAVAILABLE'))
            continue
        try:
            lookup=workflow.map_client().search(name)
            candidate,issue=choose_location(name,lookup['results'])
            if candidate is None:
                report['issues'].append(dict(kind='LOCATION',location=name,reason=issue,code='MAP_LOCATION_UNRESOLVED'))
                continue
            points[name]=coordinate(candidate);new_locations[name]=points[name]
            resolved[name]=dict(method='AUTO_GEOCODE',provider='Photon',label=candidate['label'],osm_id=candidate.get('osm_id'),
                                at=workflow.now(),matching='PRECISE_NAME_OR_ADDRESS')
        except MapError as error:
            report['issues'].append(dict(kind='LOCATION',location=name,reason=error.detail,code=error.code))
            if error.code in ('MAP_UNAVAILABLE','MAP_RATE_LIMITED','MAP_CONFIG_ERROR'):unavailable=error.detail
    available_pairs=[pair for pair in missing if pair[0] in points and pair[1] in points]
    if available_pairs:
        report_progress('正在自动计算道路通勤时间与返程',len(names),len(names))
        try:
            matrix=workflow.map_client().table(points,available_pairs,mode)
            routes=matrix['routes'];report['issues'].extend(matrix['issues'])
        except MapError as error:
            report['issues'].append(dict(kind='SERVICE',source=available_pairs[0][0],target=available_pairs[0][1],reason=error.detail,code=error.code,affected_routes=len(available_pairs)))
    report['calculated']=len(routes);report['resolved_locations']=len(new_locations)
    for issue in report['issues']:
        if 'source' not in issue:
            pair=next((pair for pair in missing if not issue.get('location') or issue['location'] in pair),None)
            if pair:issue.update(source=pair[0],target=pair[1])
    report_progress('正在保存自动通勤结果',len(names),len(names))
    # 复核版本并保存解析的地点和路线结果。在 prepare_travel 中作为回调使用。
    def save(db):
        current,current_snapshot=workflow.state(db)
        require(current==revision,'计算期间站点资料已变更，请重新生成排班建议')
        changed=bool(routes or new_locations or stale or mode!=current_snapshot.get('map_settings',{}).get('mode','cycling'))
        if changed:
            current_snapshot.setdefault('map_locations',{}).update(new_locations)
            current_snapshot.setdefault('map_location_evidence',{}).update(resolved)
            current_snapshot['map_settings']={'mode':mode}
            for source,target in stale:
                current_snapshot['travel'].get(source,{}).pop(target,None)
            for route in routes:
                current_snapshot['travel'].setdefault(route['source'],{})[route['target']]=route['minutes']
                current_snapshot.setdefault('travel_evidence',[]).append(dict(
                    **{k:v for k,v in route.items() if k not in ('geometry','cached')},method='MAP_AUTO',both=False,
                    evidence_ref=report['run_id'],initiated_by=actor,calculated_by='SYSTEM',at=workflow.now(),verification='AUTOMATIC_ESTIMATE',coordinate_system='WGS84'))
            current=workflow._save_intake_snapshot(db,current_snapshot,current)
        result={**report,'revision':current,'status':'COMPLETE' if not report['issues'] else 'NEEDS_ATTENTION'}
        db.execute('INSERT INTO auto_travel_runs VALUES(?,?,?)',(result['run_id'],current,canonical(result)))
        return result
    return workflow.mutate('travel_auto',payload,actor,save)

