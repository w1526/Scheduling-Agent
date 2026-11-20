"""Preview map estimates separately from adopting them as scheduling evidence."""
from datetime import timedelta
import json
from uuid import uuid4

from .engine import canonical, timestamp
from .intake import text
from .maps import MapClient, coordinate
from .scheduling import require
from .auto_travel import prepare_travel


class MapMixin:
    def save_map_location(self,payload,actor):
        name=text(payload,'location',300)
        point=coordinate(payload.get('point'))
        require(payload.get('confirmed') is True,'请先在地图上选择正确位置')
        def save(db):
            revision,snapshot=self._intake_snapshot(db,payload)
            changed=snapshot.get('map_locations',{}).get(name)!=point
            snapshot.setdefault('map_locations',{})[name]=point
            snapshot.setdefault('map_location_evidence',{})[name]=dict(method='MANUAL_MAP_POINT',confirmed_by=actor,at=self.now())
            latest={}
            for evidence in snapshot.get('travel_evidence',[]):
                latest[(evidence['source'],evidence['target'])]=evidence
                if evidence.get('both'):latest[(evidence['target'],evidence['source'])]=evidence
            for (source,target),evidence in latest.items():
                if changed and name in (source,target) and evidence.get('method') in ('MAP_AUTO','MAP_ESTIMATE'):
                    snapshot['travel'].get(source,{}).pop(target,None)
            return dict(status='SAVED',location=name,point=point,revision=self._save_intake_snapshot(db,snapshot,revision))
        return self.mutate('intake_review',payload,actor,save)

    def prepare_auto_travel(self,payload,actor,progress=None):
        return prepare_travel(self,payload,actor,progress)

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

    def map_client(self):
        if self._map_client is None:
            self._map_client = MapClient(self.path)
        return self._map_client

    def search_map(self, payload, actor):
        self.allow(actor, 'intake_review')
        require(isinstance(payload, dict), '地图查询参数格式无效')
        return self.map_client().search(text(payload, 'query', 300), payload.get('bias'))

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

    def apply_map_travel(self, payload, actor):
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
                source, target = route['source'], route['target']
                snapshot['travel'].setdefault(source, {})[target] = route['minutes']
                snapshot.setdefault('travel_evidence', []).append(dict(
                    source=source, target=target, minutes=route['minutes'], both=False, method='MAP_ESTIMATE',
                    evidence_ref=estimate_id, confirmed_by=actor, at=self.now(), provider=route['provider'],
                    mode=route['mode'], duration_seconds=route['duration_seconds'], distance_meters=route['distance_meters'],
                    origin=route['origin'], destination=route['destination'], queried_at=route['queried_at'], fetched_at=route['fetched_at'],
                    coordinate_system='WGS84', attribution=route['attribution']))
                snapshot.setdefault('map_locations', {}).update({source:route['origin'], target:route['destination']})
                snapshot.setdefault('map_location_evidence',{}).update({name:dict(method='MANUAL_MAP_POINT',confirmed_by=actor,at=self.now()) for name in [source,target]})
            return dict(status='SAVED', estimate_id=estimate_id, routes=[dict(source=r['source'],target=r['target'],minutes=r['minutes']) for r in estimate['routes']],
                        revision=self._save_intake_snapshot(db, snapshot, revision))
        return self.mutate('intake_review', payload, actor, operation)
