"""Preview map estimates separately from adopting them as scheduling evidence."""
from datetime import timedelta
import json
import re
from uuid import uuid4

from ..matching.engine import canonical, timestamp
from ..admission.intake import text
from .maps import MapClient, coordinate
from ..planner.scheduling import require
from .auto_travel import prepare_travel
from .location_points import address_key, confirmed_point, confirmed_selection, link_map_alias, location_key, store_map_point


class MapMixin:
    # 保存站点确认的地图位置并处理旧路线。在 workflow_routes 中注册为路由目标。
    def save_map_location(self,payload,actor):
        name=text(payload,'location',300)
        point=coordinate(payload.get('point'))
        require(payload.get('confirmed') is True,'请先在地图上选择正确位置')
        # 在事务内更新位置、版本及关联路线。在 save_map_location 中作为回调使用。
        def save(db):
            revision,snapshot=self._intake_snapshot(db,payload)
            store_map_point(snapshot,name,point,actor,self.now())
            return dict(status='SAVED',location=name,point=point,revision=self._save_intake_snapshot(db,snapshot,revision))
        return self.mutate('intake_review',payload,actor,save)

    # 为服务地址查询可选地图位置。供 do_POST 调用。
    def service_location_options(self,payload,actor):
        family = (self.account(actor) or {}).get('role') == 'FAMILY'
        self.allow(actor, 'family_submit' if family else 'intake_review')
        address = text(payload, 'address', 300, optional=True)
        query = text(payload, 'query', 300, optional=True) or address
        with self.connect() as db:
            db.execute('BEGIN')
            row = db.execute('SELECT snapshot FROM workflow_state WHERE id=1').fetchone()
            snapshot = json.loads(row['snapshot']) if row else {}
            if family:
                names = [r['location'] for r in db.execute(
                    """SELECT json_extract(body,'$.data.location') AS location FROM intake_submissions
                       WHERE kind='TASK' AND status='APPROVED'
                       AND json_extract(body,'$.owner_account_id')=? ORDER BY rowid DESC""", (actor,))]
            else:
                names = [*snapshot.get('map_locations', {}), *snapshot.get('map_location_aliases', {})]
        choices = {}
        for name in dict.fromkeys(names):
            point = confirmed_point(snapshot,name)
            if point:
                choices.setdefault(location_key(snapshot,name),dict(point=point,label=name,saved_location=name))
        matches = [dict(point=point,label=name,saved_location=name)
                   for name in dict.fromkeys(names) if address_key(name)==address_key(query)
                   and (point := confirmed_point(snapshot,name))]
        if query and not matches and not family and (point := confirmed_point(snapshot,query)):
            matches = [dict(point=point,label=query,saved_location=query)]
        common = list(choices.values())[:8]
        if not query or matches or payload.get('saved_only') is True:
            return dict(saved=common, matches=matches, results=[])
        result = self.map_client().search(query)['results']
        if not result and query == address:
            parts = re.split(r'[，,；;、\s]+|(?<=校区)|(?<=园区)|(?<=小区)|(?<=社区)|(?<=医院)',query)
            short = next((part for part in reversed(parts) if part),query)
            if 2 <= len(short) < len(query):
                area = address_key(query[:query.rfind(short)])
                anchors = [choice for choice in choices.values()
                           if area and address_key(choice['label']).startswith(area)]
                # 供 max 按标签长度挑选用于地点搜索的参考点。
                bias = max(anchors,key=lambda choice:len(choice['label']))['point'] if anchors else None
                result = self.map_client().search(short,bias)['results']
        return dict(saved=common,matches=[],results=result)

    # 将审核确认的服务位置写入任务所在快照。供 confirm_reviewed_service_location.operation、review_intake.operation 调用。
    def _adopt_service_location(self,snapshot,record,payload,actor):
        data = record['data']
        address = data['location']
        selection = confirmed_selection(payload.get('location_selection') or data.get('location_selection'),address)
        if selection is None:
            matches = [name for name in snapshot.get('map_locations', {})
                       if address_key(name)==address_key(address) and confirmed_point(snapshot,name)]
            if len(matches)==1 and matches[0]!=address and not confirmed_point(snapshot,address):
                link_map_alias(snapshot,address,matches[0])
            return
        requested = selection['saved_location']
        if requested:
            require(confirmed_point(snapshot,requested)==selection['point'],
                    '已保存的入口位置有变动，请重新选择确认')
            key = location_key(snapshot,requested)
            require(key == location_key(snapshot,address) or not confirmed_point(snapshot,address),
                    '该地址已有其他确认入口，请改用能区分两个入口的地址')
            if address != key:
                link_map_alias(snapshot,address,key)
        else:
            previous = confirmed_point(snapshot,address)
            require(previous is None or previous==selection['point'],
                    '该地址已有确认入口。请选择已保存的入口，或在通勤管理中校正位置')
            store_map_point(snapshot,address,selection['point'],actor,self.now())
        record['confirmed_service_location'] = selection

    # 为已审核任务纠正并保存服务地址位置。在 workflow_routes 中注册为路由目标。
    def confirm_reviewed_service_location(self,payload,actor):
        # 在数据库事务内为已审核任务纠正并保存服务地址位置。供 confirm_reviewed_service_location 在写事务中执行。
        def operation(db):
            revision,snapshot = self._intake_snapshot(db,payload)
            record = self._intake_record(db,payload.get('submission_id'),payload.get('expected_version'))
            require(record['kind']=='TASK' and record['status']=='APPROVED','请选择已审核的护理需求')
            task = next((e['fit_input']['task'] for e in snapshot['tasks']
                         if e['fit_input']['task']['task_id']==record['entity_id'] and not e.get('closed')),None)
            require(task and task['location']==record['data']['location'],'该任务的地址已变动，请先刷新资料')
            require(payload.get('location_selection') is not None,'请先确认服务入口')
            self._adopt_service_location(snapshot,record,payload,actor)
            self._store_intake(db,record)
            return dict(status='SAVED',revision=self._save_intake_snapshot(db,snapshot,revision))
        return self.mutate('intake_review',payload,actor,operation)

    # 为当前站点排班准备自动通勤数据。供 plan_with_travel、TravelJobs.start.execute 调用。
    def prepare_auto_travel(self,payload,actor,progress=None):
        return prepare_travel(self,payload,actor,progress)

    # 按配置准备通勤数据后执行排班。供 workflow_routes、_run_task_automation 调用。
    def plan_with_travel(self,payload,actor,replan=False):
        self.allow(actor,'solve')
        require(isinstance(payload,dict),'排班参数格式无效')
        require(type(payload.get('auto_travel',True)) is bool,'自动通勤选项无效')
        report=None
        if self.automatic_travel and payload.get('auto_travel',True):
            with self.connect() as db:revision,_=self.state(db)
            request=dict(request_id='schedule-travel-'+text(payload,'request_id',200)+'-'+str(revision),expected_revision=revision,
                         replace_assignment_ids=payload.get('replace_assignment_ids',[]) if replan else [])
            if 'travel_mode' in payload:request['mode']=payload['travel_mode']
            report=self.prepare_auto_travel(request,actor)
        else:
            with self.connect() as db:
                revision,_=self.state(db)
                row=db.execute('SELECT body FROM auto_travel_runs WHERE revision=? ORDER BY rowid DESC LIMIT 1',(revision,)).fetchone()
                if row:report=json.loads(row['body'])
        return self.plan(payload,actor,replan,travel_preparation=report)

    # 获取工作流使用的地图服务客户端。供 service_location_options、search_map 调用。
    def map_client(self):
        if self._map_client is None:
            self._map_client = MapClient(self.path)
        return self._map_client

    # 按地点文本查找地图候选。在 workflow_routes 中注册为路由目标。
    def search_map(self, payload, actor):
        self.allow(actor, 'intake_review')
        require(isinstance(payload, dict), '地图查询参数格式无效')
        return self.map_client().search(text(payload, 'query', 300), payload.get('bias'))

    # 估算两个地图点之间的通勤路线。在 workflow_routes 中注册为路由目标。
    def estimate_travel(self, payload, actor):
        self.allow(actor, 'intake_review')
        require(isinstance(payload, dict), '地图查询参数格式无效')
        source, target = text(payload, 'from', 300), text(payload, 'to', 300)
        require(source != target, '同一地点无需查询通勤时间')
        origin, destination = coordinate(payload.get('origin')), coordinate(payload.get('destination'))
        mode = payload.get('mode')
        require(mode in ('walking', 'cycling', 'driving'), '请选择步行、骑行或驾车')
        require(type(payload.get('roundtrip', True)) is bool, '往返选项无效')
        with self.connect() as db:
            revision, _ = self._intake_snapshot(db, payload)
        routes = [dict(source=source, target=target, **self.map_client().route(origin, destination, mode))]
        if payload.get('roundtrip', True):
            routes.append(dict(source=target, target=source, **self.map_client().route(destination, origin, mode)))
        created = self.now()
        result = dict(estimate_id='MAP-'+uuid4().hex, revision=revision, created_at=created,
                      expires_at=(timestamp(created)+timedelta(hours=24)).isoformat(), mode=mode, routes=routes,
                      coordinate_system='WGS84', attribution='© OpenStreetMap contributors · Photon / OSRM')
        with self.connect() as db:
            db.execute('INSERT INTO map_estimates VALUES(?,?,?)', (result['estimate_id'], created, canonical(result)))
        return result

    # 将选定地图路线的通勤时间写入站点数据。在 workflow_routes 中注册为路由目标。
    def apply_map_travel(self, payload, actor):
        # 在数据库事务内将选定地图路线的通勤时间写入站点数据。供 apply_map_travel 在写事务中执行。
        def operation(db):
            revision, snapshot = self._intake_snapshot(db, payload)
            require(payload.get('verified') is True, '请核对地图落点、出行方式与估算时间后勾选采用')
            estimate_id = text(payload, 'estimate_id', 80)
            row = db.execute('SELECT body FROM map_estimates WHERE id=?', (estimate_id,)).fetchone()
            require(row is not None, '地图查询记录不存在，请重新查询')
            estimate = json.loads(row['body'])
            require(timestamp(estimate['expires_at']) > timestamp(self.now()), '地图查询已超过 24 小时，请重新查询')
            require(estimate['revision'] == revision, '站点资料已变更，请重新查询路线后保存')
            for route in estimate['routes']:
                source = location_key(snapshot,route['source'])
                target = location_key(snapshot,route['target'])
                require(source!=target,'这两个地址已关联到同一个入口，无需登记通勤')
                store_map_point(snapshot,source,route['origin'],actor,self.now())
                store_map_point(snapshot,target,route['destination'],actor,self.now())
                snapshot['travel'].setdefault(source, {})[target] = route['minutes']
                snapshot.setdefault('travel_evidence', []).append(dict(
                    source=source, target=target, minutes=route['minutes'], both=False, method='MAP_ESTIMATE',
                    evidence_ref=estimate_id, confirmed_by=actor, at=self.now(), provider=route['provider'],
                    mode=route['mode'], duration_seconds=route['duration_seconds'], distance_meters=route['distance_meters'],
                    origin=route['origin'], destination=route['destination'], queried_at=route['queried_at'], fetched_at=route['fetched_at'],
                    coordinate_system='WGS84', attribution=route['attribution']))
            return dict(status='SAVED', estimate_id=estimate_id, routes=[dict(source=r['source'],target=r['target'],minutes=r['minutes']) for r in estimate['routes']],
                        revision=self._save_intake_snapshot(db, snapshot, revision))
        return self.mutate('intake_review', payload, actor, operation)
