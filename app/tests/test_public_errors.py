"""Business failures remain actionable without exposing diagnostic data."""
from datetime import timedelta
from http.server import ThreadingHTTPServer
from threading import Thread
from urllib.request import Request, urlopen
from urllib.error import HTTPError
import json
import logging
import pytest

from fit_model.engine import InputError, timestamp
from fit_model.public_errors import public_error_message, safe_public_text, service_start_message
from fit_model.server import handler
from tests.test_completion import prepare


@pytest.mark.parametrize('code,detail,expected', [
    ('VERSION_CONFLICT', 'service version changed', '刷新'),
    ('STALE_PROPOSAL', 'use a new proposal', '最新安排'),
    ('INVALID_INPUT', 'future service event', '当前时间'),
    ('INVALID_INPUT', 'service has not started', '先登记'),
    ('INVALID_INPUT', 'service duration must be positive', '晚于开始时间'),
    ('INVALID_INPUT', 'Invalid timezone-aware timestamp: SECRET-ID', '实际时间'),
    ('INVALID_INPUT', '全部完成须逐项确认全部服务内容', '逐项确认'),
    ('INVALID_INPUT', 'secret_database_column missing {"task_id":"T-secret"}', '联系站点管理员'),
    ('UNKNOWN_CODE', '内部失败：{"code":"TIME_WINDOW"}', '联系站点管理员'),
    ('UNKNOWN_CODE', '失效记录 T-secret', '联系站点管理员'),
])
def test_public_explanation_does_not_echo_internal_payload(code, detail, expected):
    message=public_error_message(code,detail)
    assert expected in message and safe_public_text(message)


@pytest.mark.parametrize('codes,expected', [
    (['TIME_WINDOW','AVAILABILITY'],'约定时段'),
    (['TRAVEL'],'路程安排'),
    (['NO_OVERLAP'],'其他服务'),
    (['DAILY_WORK'],'工作时长'),
    (['ADMISSION_VALID'],'人员资格'),
    (['FUTURE_RULE'],'重新核实'),
])
def test_structured_start_checks_produce_specific_advice(codes,expected):
    message=service_start_message([dict(code=c,status='FAIL',detail='T-secret') for c in codes])
    assert expected in message and safe_public_text(message)


def test_real_late_start_response_is_redacted_and_keeps_server_diagnostics(tmp_path,caplog):
    w,clock,nurse,_,a=prepare(tmp_path)
    # Same trigger as the screenshot: the scheduled service has not started,
    # and the proposed actual arrival no longer fits the agreed time window.
    clock[0]=timestamp(a['end'])+timedelta(hours=3)
    token,_=w.login(dict(username='nurse',password='nurse-password1'))
    before=w.inspect('local-admin')
    payload=dict(event_id='late',assignment_id=a['assignment_id'],expected_version=0,type='START',occurred_at=clock[0].isoformat())
    server=ThreadingHTTPServer(('127.0.0.1',0),handler(w.runs,w))
    thread=Thread(target=server.serve_forever,daemon=True);thread.start()
    url=f'http://127.0.0.1:{server.server_port}'
    caplog.set_level(logging.WARNING)
    try:
        request=Request(url+'/caregiver/services/events',data=json.dumps(payload).encode(),headers={'Content-Type':'application/json','Cookie':'care_session='+token})
        with pytest.raises(HTTPError) as error:urlopen(request,timeout=10)
        assert error.value.code==422
        data=json.load(error.value)
        assert data['error']=='INVALID_INPUT'
        assert data['detail']==data['user_message']
        assert '约定时段' in data['user_message'] and '真实到场时间' in data['user_message']
        assert all(safe_public_text(data[k]) for k in ('detail','user_message'))
        assert a['task_id'] not in json.dumps(data)
        assert 'TIME_WINDOW' not in json.dumps(data)
        assert 'TIME_WINDOW' in caplog.text and a['task_id'] in caplog.text
        assert w.inspect('local-admin')==before  # No bypass or false service start.
        # The administrative API still has diagnostics for troubleshooting.
        request=Request(url+'/services/events',data=json.dumps(dict(payload,actual_roles=a['roles'],actual_supervision=a['supervision'])).encode(),headers={'Content-Type':'application/json'})
        with pytest.raises(HTTPError) as admin_error:urlopen(request,timeout=10)
        admin_data=json.load(admin_error.value)
        assert 'TIME_WINDOW' in admin_data['detail']
        assert admin_data['user_message']==data['user_message']
    finally:
        server.shutdown();server.server_close();thread.join()
