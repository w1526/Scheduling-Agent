"""Bind submitted address wording to confirmed routing points."""

import unicodedata

from ..matching.engine import InputError
from .maps import coordinate


# 生成地点在站点快照中的查找键。供 confirmed_point、route_minutes 调用。
def location_key(snapshot, address):
    return snapshot.get('map_location_aliases', {}).get(address, address)


# 取出已确认地点的坐标。供 service_location_options、_adopt_service_location 调用。
def confirmed_point(snapshot, address):
    key = location_key(snapshot, address)
    evidence = snapshot.get('map_location_evidence', {}).get(key, {})
    if evidence.get('method') == 'MANUAL_MAP_POINT':
        return snapshot.get('map_locations', {}).get(key)
    return None


# 生成地址的规范比较键。供 service_location_options、_adopt_service_location 调用。
def address_key(address):
    return ' '.join(unicodedata.normalize('NFKC', address).casefold().split())


# 检查所选地图点是否与本次地址一致。供 _adopt_service_location、submit_intake 调用。
def confirmed_selection(value, address):
    if value is None:
        return None
    if (not isinstance(address, str) or not address or not isinstance(value, dict) or value.get('address') != address
            or value.get('confirmed') is not True):
        raise InputError('地址已修改，请重新确认服务入口')
    label = value.get('label', '')
    saved = value.get('saved_location', '')
    if not isinstance(label, str) or len(label) > 500 or not isinstance(saved, str) or len(saved) > 300:
        raise InputError('地点名称格式不正确')
    return dict(address=address, point=coordinate(value.get('point')), confirmed=True,
                label=label.strip(), saved_location=saved.strip())


# 读取指定方向的路线耗时。供 position_check、journey 调用。
def route_minutes(snapshot, origin, destination):
    if location_key(snapshot, origin) == location_key(snapshot, destination):
        return 0
    travel = snapshot.get('travel', {})
    direct = travel.get(origin, {}).get(destination)
    if direct is not None:
        return direct
    return travel.get(location_key(snapshot, origin), {}).get(location_key(snapshot, destination))


# 将地图点及核实来源写入快照。供 MapMixin.save_map_location.save、_adopt_service_location 调用。
def store_map_point(snapshot, name, point, actor, at):
    name = location_key(snapshot, name)
    changed = snapshot.get('map_locations', {}).get(name) != point
    snapshot.setdefault('map_locations', {})[name] = point
    snapshot.setdefault('map_location_evidence', {})[name] = dict(method='MANUAL_MAP_POINT', confirmed_by=actor, at=at)
    if changed:
        # 供 invalidate_mapped_routes 筛选涉及已变更地图点的地址。
        invalidate_mapped_routes(snapshot, lambda address: location_key(snapshot, address)==name)


# 使地址别名指向已确认的地图点。供 _adopt_service_location 调用。
def link_map_alias(snapshot, address, key):
    if location_key(snapshot,address) == key:
        return
    # 供 invalidate_mapped_routes 筛选受本次别名变更影响的路线。
    invalidate_mapped_routes(snapshot, lambda name: name==address)
    snapshot.setdefault('map_location_aliases', {})[address] = key
    snapshot.get('map_locations', {}).pop(address,None)
    snapshot.get('map_location_evidence', {}).pop(address,None)


# 作废受地点变更影响的地图路线。供 store_map_point、link_map_alias 调用。
def invalidate_mapped_routes(snapshot, affected):
    latest = {}
    for evidence in snapshot.get('travel_evidence', []):
        source, target = evidence['source'], evidence['target']
        latest[source, target] = evidence
        if evidence.get('both'):
            latest[target, source] = evidence
    for (source, target), evidence in latest.items():
        if (affected(source) or affected(target)) and evidence.get('method') in ('MAP_AUTO', 'MAP_ESTIMATE'):
            snapshot['travel'].get(source, {}).pop(target, None)
