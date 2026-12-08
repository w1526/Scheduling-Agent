"""Keyless Photon place search and OSRM routing, with shared throttling and SQLite cache."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import math
import os
import sqlite3
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from ..matching.engine import InputError, canonical

ATTRIBUTION = '© OpenStreetMap contributors · Photon / OSRM'
MODES = {'walking': ('foot', 'walking'), 'cycling': ('bike', 'cycling'), 'driving': ('car', 'driving')}
_network_lock = threading.Lock()
_last_request = 0.0


class MapError(Exception):
    # 保存地图服务的错误代码、详情及状态。创建 MapError 实例时调用。
    def __init__(self, code, detail, status=503):
        self.code, self.detail, self.status = code, detail, status
        super().__init__(detail)


# 读取并校验经纬度坐标。供 MapClient.search、route 调用。
def coordinate(value):
    if not isinstance(value, dict):
        raise InputError('请先选择或填写地图位置')
    result = {}
    for key, low, high in [('lon', -180, 180), ('lat', -90, 90)]:
        number = value.get(key)
        if isinstance(number, bool) or not isinstance(number, (int, float)) or not math.isfinite(number) or not low <= number <= high:
            raise InputError('地图经纬度无效，请使用 WGS84 坐标')
        result[key] = round(number, 7)
    return result


# 校验地图服务接口地址。供 MapClient.__init__ 调用。
def _endpoint(value):
    parts = urlsplit(value)
    local = parts.hostname in ('localhost', '127.0.0.1', '::1')
    if not parts.hostname or parts.username or parts.password or parts.query or parts.fragment or not (parts.scheme == 'https' or parts.scheme == 'http' and local):
        raise MapError('MAP_CONFIG_ERROR', '地图服务地址配置无效：远程服务需使用 HTTPS，自建本机服务可使用 HTTP')
    return value.rstrip('/')


class MapClient:
    # 配置地图请求端点及本地缓存。创建 MapClient 实例时调用。
    def __init__(self, path, *, geocoder_url=None, route_urls=None):
        self.path = str(path)
        self.geocoder_url = _endpoint(geocoder_url or os.environ.get('CARE_PHOTON_URL', 'https://photon.komoot.io'))
        self.route_urls = {
            mode: _endpoint((route_urls or {}).get(mode) or os.environ.get('CARE_OSRM_'+mode.upper()+'_URL', 'https://routing.openstreetmap.de/routed-'+profile))
            for mode, (profile, _) in MODES.items()
        }
        with sqlite3.connect(self.path, timeout=15) as db:
            db.execute('CREATE TABLE IF NOT EXISTS map_cache(key TEXT PRIMARY KEY,created_at REAL NOT NULL,body TEXT NOT NULL)')

    # 从缓存或外部接口读取地图 JSON 结果。供 MapClient.search、route 调用。
    def _json(self, url, ttl):
        key = sha256(url.encode()).hexdigest()
        with sqlite3.connect(self.path, timeout=15) as db:
            cached = db.execute('SELECT created_at,body FROM map_cache WHERE key=?', (key,)).fetchone()
        if cached and time.time()-cached[0] < ttl:
            return json.loads(cached[1]), True, cached[0]
        # A single process-wide lock also covers requests from different HTTP threads.
        global _last_request
        with _network_lock:
            # Another thread may have populated this exact request while we waited.
            with sqlite3.connect(self.path, timeout=15) as db:
                cached = db.execute('SELECT created_at,body FROM map_cache WHERE key=?', (key,)).fetchone()
            if cached and time.time()-cached[0] < ttl:
                return json.loads(cached[1]), True, cached[0]
            delay = 1.1-(time.monotonic()-_last_request)
            if delay > 0:
                time.sleep(delay)
            _last_request = time.monotonic()
            try:
                request = Request(url, headers={'User-Agent': 'AnhuCareScheduling/0.3 (local care scheduling prototype)', 'Accept': 'application/json'})
                with urlopen(request, timeout=15) as response:
                    raw = response.read(4_000_001)
                if len(raw) > 4_000_000:
                    raise MapError('MAP_RESPONSE_INVALID', '地图服务返回的路线过大，请缩小查询范围')
                # 供 json.loads 拒绝地图响应中的非标准数值常量。
                data = json.loads(raw, parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
            except HTTPError as exc:
                if exc.code == 429:
                    raise MapError('MAP_RATE_LIMITED', '公共地图服务请求过多，请稍后再试；已保存的通勤资料仍可使用') from exc
                raise MapError('MAP_UNAVAILABLE', '地图服务暂时不可用，请稍后重试或手动登记通勤时间') from exc
            except (URLError, OSError, TimeoutError) as exc:
                raise MapError('MAP_UNAVAILABLE', '无法连接地图服务，请检查网络后重试；也可以手动登记通勤时间') from exc
            except (ValueError, UnicodeError) as exc:
                raise MapError('MAP_RESPONSE_INVALID', '地图服务返回格式异常，本次没有保存通勤时间') from exc
            # Negative search results are cached too, avoiding repeated public requests.
            fetched_at = time.time()
            with sqlite3.connect(self.path, timeout=15) as db:
                db.execute('INSERT OR REPLACE INTO map_cache VALUES(?,?,?)', (key, fetched_at, canonical(data)))
        return data, False, fetched_at

    # 搜索地名或地址对应的地图候选。处理时调用 coordinate。
    def search(self, query, bias=None):
        params = {'q': query, 'limit': 5}
        if bias is not None:
            params.update(coordinate(bias))
        data, cached, fetched_at = self._json(self.geocoder_url+'/api/?'+urlencode(params), 30*86400)
        if not isinstance(data, dict) or not isinstance(data.get('features'), list):
            raise MapError('MAP_RESPONSE_INVALID', '地点服务返回格式异常，请重试')
        results = []
        for feature in data['features'][:5]:
            try:
                lon, lat = feature['geometry']['coordinates']
                point = coordinate({'lon': lon, 'lat': lat})
                props = feature['properties']
                parts = [props.get(k) for k in ['name', 'street', 'housenumber', 'district', 'city', 'state', 'country']]
                label = ' · '.join(dict.fromkeys(str(p) for p in parts if p))[:500]
                if not label:
                    continue
                address={k:str(props[k])[:200] for k in ['name','street','housenumber','city','district','state','country','osm_key','osm_value'] if props.get(k)}
                results.append({**point, 'label': label, 'address':address, 'provider': 'Photon', 'osm_type': str(props.get('osm_type', ''))[:10], 'osm_id': str(props.get('osm_id', ''))[:30]})
            except (AttributeError, KeyError, TypeError, ValueError, InputError):
                continue
        return dict(results=results, cached=cached, fetched_at=datetime.fromtimestamp(fetched_at,timezone.utc).isoformat(), attribution=ATTRIBUTION, coordinate_system='WGS84')

    # 计算指定出行方式下的两点路线。供 estimate_travel 等地图路线查询使用。
    def route(self, origin, destination, mode):
        if mode not in MODES:
            raise InputError('请选择步行、骑行或驾车')
        origin, destination = coordinate(origin), coordinate(destination)
        profile = MODES[mode][1]
        points = f"{origin['lon']},{origin['lat']};{destination['lon']},{destination['lat']}"
        url = self.route_urls[mode]+'/route/v1/'+profile+'/'+points+'?'+urlencode({'overview': 'simplified', 'geometries': 'geojson', 'steps': 'false', 'alternatives': 'false'})
        data, cached, fetched_at = self._json(url, 86400)
        if not isinstance(data, dict) or data.get('code') != 'Ok' or not isinstance(data.get('routes'), list) or not data['routes']:
            raise MapError('MAP_NO_ROUTE', '地图没有找到可通行路线，请核对地图落点或改用其他出行方式', 422)
        route = data['routes'][0]
        if not isinstance(route, dict):
            raise MapError('MAP_RESPONSE_INVALID', '地图路线格式无效，请重新查询')
        seconds, distance = route.get('duration'), route.get('distance')
        if any(isinstance(n, bool) or not isinstance(n, (int, float)) or not math.isfinite(n) or n < 0 for n in [seconds, distance]):
            raise MapError('MAP_RESPONSE_INVALID', '地图返回的距离或时间无效，本次没有保存通勤时间')
        geometry = route.get('geometry')
        if not isinstance(geometry, dict) or geometry.get('type') != 'LineString' or not isinstance(geometry.get('coordinates'), list) or len(geometry['coordinates']) < 2:
            raise MapError('MAP_RESPONSE_INVALID', '地图未返回有效的道路路线，请重试')
        try:
            for lon, lat in geometry['coordinates']:
                coordinate({'lon': lon, 'lat': lat})
        except (TypeError, ValueError, InputError) as exc:
            raise MapError('MAP_RESPONSE_INVALID', '地图路线坐标无效，请重试') from exc
        waypoints = data.get('waypoints', [])
        if not isinstance(waypoints, list) or len(waypoints) != 2 or not all(isinstance(p,dict) for p in waypoints):
            raise MapError('MAP_RESPONSE_INVALID', '地图缺少起终点落点信息，请重新查询')
        snap_distances = [p.get('distance') for p in waypoints]
        if any(isinstance(n, bool) or not isinstance(n, (int, float)) or not math.isfinite(n) or n < 0 for n in snap_distances):
            raise MapError('MAP_RESPONSE_INVALID', '地图起终点落点距离无效，请重新查询')
        if max(snap_distances) > 250:
            raise MapError('MAP_POINT_TOO_FAR', '所选位置距离可通行道路超过 250 米，请在地图上选择实际入口后重试', 422)
        minutes = max(1, math.ceil(seconds/60))
        if minutes > 1440:
            raise MapError('MAP_ROUTE_TOO_LONG', '路线超过一天，请核对地点；当前系统用于本地照护排班', 422)
        return dict(provider='OSRM', mode=mode, origin=origin, destination=destination, duration_seconds=seconds,
                    distance_meters=distance, minutes=minutes, geometry=geometry, snap_distances=snap_distances,
                    cached=cached, fetched_at=datetime.fromtimestamp(fetched_at,timezone.utc).isoformat(),
                    queried_at=datetime.now(timezone.utc).isoformat(), attribution=ATTRIBUTION)

    # 批量计算有方向的地点对通勤时间。供 prepare_travel 批量补算路线时调用。
    def table(self, locations, pairs, mode):
        """Calculate directed road times in one request; unreachable pairs stay unresolved."""
        if mode not in MODES:
            raise InputError('请选择步行、骑行或驾车')
        names=sorted({name for pair in pairs for name in pair})
        if not names or len(names)>64:
            raise MapError('MAP_TOO_MANY_POINTS','本次地点较多，请按服务范围分批处理，或配置自建地图服务',422)
        points={name:coordinate(locations[name]) for name in names}
        coordinates=';'.join(f"{points[name]['lon']},{points[name]['lat']}" for name in names)
        url=self.route_urls[mode]+'/table/v1/'+MODES[mode][1]+'/'+coordinates+'?annotations=duration,distance'
        data,cached,fetched_at=self._json(url,86400)
        if not isinstance(data,dict) or data.get('code')!='Ok':
            raise MapError('MAP_NO_ROUTE','地图未能返回道路通勤时间，请核对地点或稍后重试',422)
        count=len(names)
        for field in ['durations','distances']:
            matrix=data.get(field)
            if not isinstance(matrix,list) or len(matrix)!=count or any(not isinstance(row,list) or len(row)!=count for row in matrix):
                raise MapError('MAP_RESPONSE_INVALID','地图通勤表格式异常，本次未采用该响应')
        sources,destinations=data.get('sources'),data.get('destinations')
        if not all(isinstance(array,list) and len(array)==count and all(isinstance(p,dict) for p in array) for array in [sources,destinations]):
            raise MapError('MAP_RESPONSE_INVALID','地图未返回完整道路落点信息')
        index={name:i for i,name in enumerate(names)}
        routes,issues=[],[]
        for source,target in sorted(pairs):
            i,j=index[source],index[target]
            seconds,distance=data['durations'][i][j],data['distances'][i][j]
            snaps=[sources[i].get('distance'),destinations[j].get('distance')]
            # 供 table 检查路线数值是否有限、非负且不是布尔值。
            valid=lambda n:isinstance(n,(int,float)) and not isinstance(n,bool) and math.isfinite(n) and n>=0
            if not all(valid(n) for n in snaps):
                raise MapError('MAP_RESPONSE_INVALID','地图道路落点距离无效')
            if max(snaps)>250:
                issues.append(dict(kind='ROUTE',source=source,target=target,code='MAP_POINT_TOO_FAR',reason='位置距可通行道路超过 250 米，请校正到实际入口'))
                continue
            if seconds is None or distance is None:
                issues.append(dict(kind='ROUTE',source=source,target=target,code='MAP_NO_ROUTE',reason='没有找到该方向的可通行路线'))
                continue
            if not valid(seconds) or not valid(distance):
                raise MapError('MAP_RESPONSE_INVALID','地图返回了无效的通勤时间或距离')
            minutes=max(1,math.ceil(seconds/60))
            if minutes>1440:
                issues.append(dict(kind='ROUTE',source=source,target=target,code='MAP_ROUTE_TOO_LONG',reason='通勤超过一天，请核对地址'))
                continue
            routes.append(dict(source=source,target=target,provider='OSRM',mode=mode,origin=points[source],destination=points[target],
                               minutes=minutes,duration_seconds=seconds,distance_meters=distance,snap_distances=snaps,cached=cached,
                               queried_at=datetime.now(timezone.utc).isoformat(),fetched_at=datetime.fromtimestamp(fetched_at,timezone.utc).isoformat(),attribution=ATTRIBUTION))
        return dict(routes=routes,issues=issues,cached=cached)
