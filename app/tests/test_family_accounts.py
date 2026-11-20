"""Family form accounts own their records and cannot claim old or peer requests."""
import json
import threading
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from fit_model.server import handler
from fit_model.workflow import Workflow, WorkflowError
from tests.test_intake import NOW, timestamp, task_data


def test_family_defaults_are_private_persistent_and_do_not_rewrite_requests(tmp_path):
    w=Workflow(tmp_path/'defaults.db',clock=lambda:timestamp(NOW))
    profile=dict(elder_name='老人一',contact_name='联系人一',phone='13200000000',submitted_by='SELF',location='')
    a=w.create_account(dict(username='first',password='abc1234',basic_profile=profile),'FAMILY')
    b=w.create_account(dict(username='second',password='abc1234'),'FAMILY')
    assert w.family_state(a['id'])['basic_profile']['contact_name']=='联系人一'
    assert w.family_state(b['id'])['basic_profile'] is None
    saved=w.submit_intake(dict(request_id='request',data=task_data()),a['id'],'TASK')
    updated=w.save_family_profile(dict(request_id='update',expected_version=1,basic_profile=dict(profile,contact_name='新联系人'),account_id=b['id']),a['id'])
    assert updated['version']==2
    assert w.family_state(a['id'])['intake']==[saved]
    assert w.family_state(b['id'])['basic_profile'] is None
    restored=Workflow(w.path,clock=lambda:timestamp(NOW))
    assert restored.family_state(a['id'])['basic_profile']['contact_name']=='新联系人'
    with pytest.raises(WorkflowError) as error:
        w.save_family_profile(dict(request_id='stale',expected_version=1,basic_profile=profile),a['id'])
    assert error.value.code=='VERSION_CONFLICT'
    for invalid in (dict(profile,phone='123'),dict(profile,elder_name=''),dict(profile,submitted_by='FAMILY')):
        with pytest.raises(WorkflowError):w.create_account(dict(username='baduser',password='abc1234',basic_profile=invalid),'FAMILY')
    with w.connect() as db:assert not db.execute("SELECT 1 FROM accounts WHERE username='baduser'").fetchone()


def test_family_record_ownership_and_resubmission(tmp_path):
    w=Workflow(tmp_path/'family.db',clock=lambda:timestamp(NOW))
    a=w.create_account(dict(username='alice',password='abc1234'),'FAMILY')
    b=w.create_account(dict(username='bob',password='abc1234'),'FAMILY')
    legacy=w.submit_intake(dict(request_id='legacy',data=task_data()),'local-admin','TASK')
    saved=w.submit_intake(dict(request_id='own',data=task_data(),owner_account_id=b['id']),a['id'],'TASK')
    assert saved['owner_account_id']==a['id']
    assert w.family_state(a['id'])['intake']==[saved]
    assert w.family_state(b['id'])['intake']==[]
    for record in (saved,legacy):
        with pytest.raises(WorkflowError) as error:
            w.submit_intake(dict(request_id='claim-'+record['submission_id'],data=task_data(),
                submission_id=record['submission_id'],expected_version=record['version']),b['id'],'TASK')
        assert error.value.code=='FORBIDDEN'
    returned=w.review_intake(dict(request_id='return',submission_id=saved['submission_id'],expected_version=1,
        decision='RETURN',reason='请补充说明'),'local-admin')
    data=task_data();data['notes']='已补充'
    renewed=w.submit_intake(dict(request_id='renew',submission_id=saved['submission_id'],expected_version=returned['version'],data=data),a['id'],'TASK')
    assert renewed['entity_id']==saved['entity_id'] and renewed['status']=='PENDING'
    assert renewed['owner_account_id']==a['id'] and len(renewed['reviews'])==1
    assert w.family_state(b['id'])['intake']==[]
    assert len(w.inspect('local-admin')['intake'])==2


def test_family_http_requires_login_and_ignores_client_identity(tmp_path):
    w=Workflow(tmp_path/'http.db',clock=lambda:timestamp(NOW))
    server=ThreadingHTTPServer(('127.0.0.1',0),handler(w.runs,w))
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    base=f'http://127.0.0.1:{server.server_port}'
    def request(path,data=None,cookie=None):
        headers={'Content-Type':'application/json','X-Workbench-Portal':'admin'}
        if cookie:headers['Cookie']=cookie
        return urlopen(Request(base+path,data=json.dumps(data).encode() if data is not None else None,headers=headers),timeout=10)
    try:
        delete_path = '/family/tasks/delete'
        for path,data in [('/family/state',None),('/family/tasks',dict(request_id='anonymous',data=task_data())),(delete_path,{})]:
            with pytest.raises(HTTPError) as error:request(path,data)
            assert error.value.code==401
        response=request('/workflow/elder/records')
        assert response.url.endswith('/workflow/elder/login')
        with request('/auth/register-family',dict(username='familyone',password='abc1234')) as response:
            cookie=response.headers['Set-Cookie'].split(';')[0]
            account=json.load(response)['account']
        saved=json.load(request('/family/tasks',dict(request_id='one',data=task_data(),actor='local-admin'),cookie))
        assert saved['owner_account_id']==account['id']
        assert json.load(request('/family/state',cookie=cookie))['intake']==[saved]
        assert json.load(request('/public/state'))['intake']==[]
        assert json.load(request('/public/state',cookie=cookie))['intake']==[]
        for path in ['/system/state','/intake/history/'+saved['submission_id']]:
            with pytest.raises(HTTPError) as error:request(path,cookie=cookie)
            assert error.value.code==403
        assert request('/workflow/elder',cookie=cookie).url.endswith('/workflow/elder')
        deletion = dict(request_id='delete-one', submission_id=saved['submission_id'], expected_version=saved['version'])
        with pytest.raises(HTTPError) as error:
            request(delete_path, deletion, cookie)
        assert error.value.code == 409
        returned = w.review_intake(dict(request_id='return', submission_id=saved['submission_id'],
            expected_version=saved['version'], decision='RETURN', reason='请补充说明'), 'local-admin')
        with pytest.raises(HTTPError) as error:
            request(delete_path, deletion, cookie)
        assert error.value.code == 409
        deletion['expected_version'] = returned['version']
        with request('/auth/register-family',dict(username='familytwo',password='abc1234')) as response:
            peer_cookie = response.headers['Set-Cookie'].split(';')[0]
        with pytest.raises(HTTPError) as error:
            request(delete_path, dict(deletion, owner_account_id=account['id']), peer_cookie)
        assert error.value.code == 403
        assert json.load(request('/family/state',cookie=cookie))['intake'] == [returned]
        for _ in range(2):
            assert json.load(request(delete_path, deletion, cookie)) == dict(submission_id=saved['submission_id'], status='DELETED')
        assert json.load(request('/family/state',cookie=cookie))['intake'] == []
        assert not w.inspect('local-admin')['intake']
        request('/auth/logout',{},cookie).close()
        with pytest.raises(HTTPError) as error:request('/family/state',cookie=cookie)
        assert error.value.code==401
    finally:
        server.shutdown();server.server_close();thread.join()
