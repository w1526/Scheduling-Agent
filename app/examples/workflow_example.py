"""Confirmed synthetic input; no real care, employment or payment rules."""
from copy import deepcopy
import json
from pathlib import Path
from datetime import datetime, timedelta, timezone
from .build_example import example


# 构造包含人员和任务的站点示例快照。供 live_example 调用。
def site_example():
    first=example()
    first['task']['time_window']={'start':'2026-10-24T09:00:00+08:00','end':'2026-10-24T10:00:00+08:00'}
    first['task']['location']='HOME_1'
    second=deepcopy(first)
    # 递归替换示例中关联的标识。供 site_example 调用。
    def rebind(obj):
        if isinstance(obj,dict):
            if obj.get('task_id')=='T1':obj['task_id']='T2'
            for v in obj.values():rebind(v)
        elif isinstance(obj,list):
            for v in obj:rebind(v)
    rebind(second)
    second.update(request_id='demo-T2',snapshot_id='demo-T2')
    second['task'].update(elder_id='E2',location='HOME_2')
    second['feedback']=[]
    for w in second['workers'][1:]:w['admission']['care']['authorization']['status']='UNVERIFIED'
    entries=[dict(fit_input=p,priority=1,priority_confirmed_by='demo',payment_status='NOT_REQUIRED',equipment_status='NOT_REQUIRED',structure='SYNCHRONOUS_DISTINCT',candidate_scope_complete=True,expected_worker_ids=[w['worker_id'] for w in p['workers']]) for p in (first,second)]
    workers={wid:dict(version=1,ledger_complete=True,daily_limit_minutes=480,weekly_limit_minutes=2400,ledger=[],supervision_grants=[],
        availability=[dict(start='2026-10-24T08:00:00+08:00',end='2026-10-24T18:00:00+08:00',start_location='BASE',end_location='BASE')]) for wid in ('LI','ZHAO','WU')}
    locations=['BASE','HOME_1','HOME_2']
    return dict(site_id='DEMO_SITE',rules_version='DEMO-ONLY-1',
        rules=dict(grid_minutes=15,buffer_minutes=5,rest_minutes=30,max_continuous_minutes=240,travel_counts_as_work=True,confirmed_by='demo',evidence_ref='DEMO_RULES'),
        tasks=entries,workers=workers,travel={a:{b:0 if a==b else 20 for b in locations} for a in locations})


# 按给定时刻平移样例日期以便演示排班。供 get_page 调用。
def live_example(now):
    """Move only synthetic demo dates so the workbench always plans tomorrow."""
    now=datetime.fromisoformat(now) if isinstance(now,str) else now
    local=timezone(timedelta(hours=8))
    shift=timedelta(days=(now.astimezone(local).date()-datetime(2026,10,23).date()).days)
    # 递归平移嵌套记录中的时间。供 live_example 调用。
    def move(value):
        if isinstance(value,dict):return {k:move(v) for k,v in value.items()}
        if isinstance(value,list):return [move(v) for v in value]
        if isinstance(value,str) and len(value)>18 and value[4:5]=='-' and value[10:11]=='T':
            try:return (datetime.fromisoformat(value)+shift).isoformat()
            except ValueError:pass
        return value
    result=move(site_example())
    for entry in result['tasks']:entry['fit_input']['as_of']=now.isoformat()
    return result


if __name__=='__main__':
    Path(__file__).with_name('workflow.json').write_text(json.dumps(site_example(),ensure_ascii=False,indent=2),encoding='utf-8')
