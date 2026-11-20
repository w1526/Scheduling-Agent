"""Deterministic map responses for offline tests. Never contacts a map provider."""
import math
from fit_model.maps import MapError

ORIGIN={'lon':121.4,'lat':31.0}
DESTINATION={'lon':121.41,'lat':31.01}


class FakeMaps:
    def __init__(self):self.calls=[]

    def search(self,query,bias=None):
        self.calls.append(('search',query,bias))
        if query=='服务不可用':raise MapError('MAP_UNAVAILABLE','测试地图服务不可用，请稍后重试或手动登记')
        point=DESTINATION if '住所' in query or 'HOME' in query else ORIGIN
        if query=='第二住所':point={'lon':121.42,'lat':31.02}
        results=[] if query=='无结果' else [dict(**point,label=query+' · 测试地图地点',provider='Photon',address={'name':query,'osm_value':'building'})]
        if query=='模糊地址':results.append(dict(**DESTINATION,label=query+' · 另一测试位置',provider='Photon',address={'name':query,'osm_value':'building'}))
        return dict(results=results,cached=False,coordinate_system='WGS84',attribution='© OpenStreetMap contributors · Photon / OSRM')

    def route(self,origin,destination,mode):
        self.calls.append(('route',origin,destination,mode))
        seconds=(120.1 if origin['lon']<destination['lon'] else 301) * (3 if mode=='walking' else .5 if mode=='driving' else 1)
        stamp=self.clock() if hasattr(self,'clock') else '2026-10-30T00:00:00+00:00'
        return dict(provider='OSRM',mode=mode,origin=origin,destination=destination,duration_seconds=seconds,minutes=max(1,math.ceil(seconds/60)),
                    distance_meters=750 if origin['lon']<destination['lon'] else 930,
                    geometry={'type':'LineString','coordinates':[[origin['lon'],origin['lat']],[destination['lon'],destination['lat']]]},
                    snap_distances=[0,0],cached=False,queried_at=stamp,fetched_at=stamp,
                    attribution='© OpenStreetMap contributors · Photon / OSRM')

    def table(self,locations,pairs,mode):
        self.calls.append(('table',list(pairs),mode))
        return dict(routes=[dict(source=source,target=target,**self.route(locations[source],locations[target],mode)) for source,target in pairs],issues=[],cached=False)
