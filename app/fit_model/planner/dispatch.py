"""Authoritative reported locations and a present-time departure bound.

No planned appointment is treated as proof that a person already departed.
Location reports are operator-attested facts, not GPS observations.
"""
from datetime import timedelta, timezone

from ..matching.engine import InputError, timestamp
from ..travel.location_points import location_key, route_minutes
LOCAL=timezone(timedelta(hours=8))


# 在调度输入不满足约束时抛出校验错误。供 check_dispatch_state 调用。
def need(condition, message):
    if not condition:
        raise InputError(message)


# 核查护工当前位置或在途记录的结构。供 dispatch_origin、check_snapshot 调用。
def check_dispatch_state(state):
    need(isinstance(state, dict), '当前位置记录格式不正确')
    need(state.get('status') in ('AT_LOCATION', 'IN_TRANSIT', 'SERVING'), '当前位置状态不支持')
    for key in ('location', 'evidence_ref', 'confirmed_by'):
        need(isinstance(state.get(key), str) and bool(state[key].strip()), '当前位置记录缺少 '+key)
    observed, available = timestamp(state['observed_at']), timestamp(state['available_at'])
    need(available >= observed, '可出发或预计到达时间不能早于位置记录时间')
    if state['status'] == 'IN_TRANSIT':
        need(isinstance(state.get('destination'), str) and bool(state['destination'].strip()), '请填写在途目的地')
        need(state['destination'] != state['location'] and available > observed, '在途起终点或预计到达时间不正确')


# 根据调度记录及既有活动推导实际出发点。供 position_check 调用。
def dispatch_origin(worker, items, at, *, observed_arrival=False):
    """Last known physical point, never a backdated departure at scheduling time."""
    state = worker.get('dispatch_state')
    observations = []
    if state is not None:
        check_dispatch_state(state)
        observed = timestamp(state['observed_at'])
        if observed > at:
            return dict(issue='POSITION_OBSERVATION_AFTER_TIME')
        available = timestamp(state['available_at'])
        observations.append(dict(location=state.get('destination') if state['status']=='IN_TRANSIT' else state['location'],
            observed=observed, reached=available if state['status'] in ('IN_TRANSIT','SERVING') else observed,
            available=available, status=state['status'], source='REPORTED_POSITION'))
    for item in items:
        start, end = timestamp(item['start']), timestamp(item['end'])
        if start > at or not (item.get('actual') or item.get('started') or item.get('external')):
            continue
        ongoing = start <= at < end
        observations.append(dict(location=item['location'], observed=start if ongoing else end,
            reached=end, available=end, status='SERVING' if ongoing else 'AT_LOCATION', source='RECORDED_ACTIVITY'))
    # 供 max 选择最近观测到的位置。
    point = max(observations, key=lambda p:p['observed'], default=None)
    # 为 sorted 解析可用时段起点并按先后排序。
    windows = sorted(worker['availability'], key=lambda w:timestamp(w['start']))
    current = [w for w in windows if timestamp(w['start'])<=at<timestamp(w['end'])]
    # A position from a previous shift does not attest today's attendance.
    if point and current and point['observed'].astimezone(LOCAL).date() < timestamp(current[0]['start']).astimezone(LOCAL).date():
        point = None
    future = [w for w in windows if at<=timestamp(w['start'])]
    if point and future and not current and point['available']<=timestamp(future[0]['start']) and point['observed'].astimezone(LOCAL).date()<timestamp(future[0]['start']).astimezone(LOCAL).date():
        point=None
    if point:
        if point['status']=='IN_TRANSIT' and point['available']<at and not observed_arrival:
            return dict(issue='TRANSIT_ARRIVAL_UPDATE_REQUIRED')
        return point
    if future and (not current or timestamp(future[0]['start'])==at):
        window=future[0];start=timestamp(window['start'])
        return dict(location=window['start_location'], observed=start, reached=start, available=start,
                    status='AT_LOCATION',source='FUTURE_SHIFT_START')
    if observed_arrival:
        # START itself attests a real arrival. Legacy commitments may prove a
        # journey from the declared shift start, but a new proposal may not.
        containing=[w for w in windows if timestamp(w['start'])<=at<=timestamp(w['end'])]
        if containing:
            window=containing[0];start=timestamp(window['start'])
            return dict(location=window['start_location'],observed=start,reached=start,available=start,
                        status='AT_LOCATION',source='ATTESTED_ARRIVAL_FROM_SHIFT')
    return dict(issue='CURRENT_LOCATION_REQUIRED')


# 计算从已知位置到任务地点是否来得及。供 validate、event.operation 调用。
def position_check(snapshot, worker_id, worker, items, target, start, at, *, observed_arrival=False):
    point=dispatch_origin(worker, items, at, observed_arrival=observed_arrival)
    detail=dict(worker_id=worker_id, destination=target, service_start=start.isoformat())
    if point.get('issue'):
        return dict(code=point['issue'], status='FAIL', detail=detail)
    origin=point['location']
    travel=route_minutes(snapshot,origin,target)
    detail.update(origin=origin,source=point['source'],position_observed_at=point['observed'].isoformat(),travel_minutes=travel)
    if travel is None:
        return dict(code='CURRENT_POSITION_ROUTE_REQUIRED',status='FAIL',detail=detail)
    if location_key(snapshot,origin)==location_key(snapshot,target):
        earliest=max(point['available'],point['reached']+timedelta(minutes=snapshot['rules']['buffer_minutes']))
        if not observed_arrival:earliest=max(at,earliest)
    else:
        departure=point['available'] if observed_arrival else max(at,point['available'])
        earliest=departure+timedelta(minutes=travel+snapshot['rules']['buffer_minutes'])
    detail.update(earliest_start=earliest.isoformat())
    return dict(code='CURRENT_POSITION_TRAVEL',status='PASS' if earliest<=start else 'FAIL',detail=detail)
