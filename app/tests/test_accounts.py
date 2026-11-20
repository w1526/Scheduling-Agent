"""Account persistence, ownership and HTTP authorization regression tests."""
import json
import base64
import threading
from datetime import timedelta
from http.server import ThreadingHTTPServer
from urllib.request import Request, urlopen
from urllib.error import HTTPError

import pytest

from fit_model.engine import InputError, timestamp
from fit_model.workflow import Workflow, WorkflowError
from fit_model.server import handler
from tests.test_intake import worker_data
from tests.test_workflow import accept
from examples.workflow_example import site_example


@pytest.fixture
def account_env(tmp_path):
    clock=[timestamp('2026-10-23T10:00:00+08:00')]
    w=Workflow(tmp_path/'accounts.db',clock=lambda:clock[0],automatic_travel=False)
    admin=w.create_account(dict(username='manager',password='manager-password1'),'ADMIN')
    return w,clock,admin


def credentials(name):return dict(username=name,password=name+'-password1')


@pytest.mark.parametrize('role',['FAMILY','CAREGIVER','ADMIN'])
@pytest.mark.parametrize('password',['abc1234','ABC1234','abc1234!'])
def test_registration_accepts_seven_character_letter_digit_password(tmp_path,role,password):
    w=Workflow(tmp_path/'passwords.db')
    account=w.create_account(dict(username='newuser',password=password),role)
    _,logged_in=w.login(dict(username='newuser',password=password))
    assert logged_in['id']==account['id']


@pytest.mark.parametrize('password',['abc123','abcdefgh','12345678','',None,'a1'+'b'*127])
def test_registration_rejects_password_outside_letter_digit_rule(tmp_path,password):
    w=Workflow(tmp_path/'passwords.db')
    with pytest.raises(WorkflowError) as error:
        w.create_account(dict(username='newuser',password=password),'FAMILY')
    assert error.value.code=='INVALID_PASSWORD'


def test_caregiver_online_confirmation_scope_lifecycle(account_env):
    w,clock,admin=account_env
    w.import_snapshot(dict(request_id='seed',expected_revision=0,snapshot=site_example()),'local-admin')
    p=w.plan(dict(request_id='plan'),'local-admin')
    a=p['assignments'][0];wid=a['roles'][0]['worker_id']
    owner=w.create_account(dict(**credentials('owner'),worker_id=wid),actor=admin['id'])
    stranger=w.create_account(credentials('stranger'))
    payload=dict(request_id='online',proposal_id=p['proposal_id'],proposal_version=1,task_id=a['task_id'],kind='WORKER',person_id=wid,mode='SELF',decision='ACCEPT',valid_until=p['expires_at'])
    pending=w.caregiver_state(owner['id'])['pending_confirmations']
    assert pending and all(x['decision']=='UNKNOWN' for x in pending)
    assert w.caregiver_state(stranger['id'])['pending_confirmations']==[]
    for actor in (stranger['id'],admin['id']):
        with pytest.raises(WorkflowError) as e:w.confirm(payload,actor)
        assert e.value.status==403
    for changes in (dict(kind='ELDER'),dict(mode='PROXY'),dict(task_id='other-task'),dict(proposal_version=2)):
        with pytest.raises((WorkflowError,InputError)):w.confirm(dict(payload,**changes),owner['id'])
    result=w.confirm(dict(payload,confirmation_source='PHONE',capture_method='ADMIN_RECORDED'),owner['id'])
    assert result['capture_method']=='CAREGIVER_ONLINE' and result['confirmation_source']=='ONLINE'
    assert result['recorded_by']==owner['id']
    assert w.confirm(dict(payload,confirmation_source='PHONE',capture_method='ADMIN_RECORDED'),owner['id'])==result
    assert any(x['decision']=='ACCEPT' for x in w.caregiver_state(owner['id'])['pending_confirmations'])
    with pytest.raises(WorkflowError):w.commit(dict(commit_key='incomplete',proposal_id=p['proposal_id'],proposal_version=1),admin['id'])
    # Existing workflow still requires every elder, executor and supervisor.
    accept(w,p)
    final=w.confirm(dict(payload,request_id='online-final'),owner['id'])
    assert final['capture_method']=='CAREGIVER_ONLINE'
    committed=w.commit(dict(commit_key='complete',proposal_id=p['proposal_id'],proposal_version=1),admin['id'])
    assert committed['assignments'] and not w.caregiver_state(owner['id'])['pending_confirmations']
    with pytest.raises(WorkflowError):w.confirm(dict(payload,request_id='after-commit'),owner['id'])


def test_online_refusal_and_expiry(account_env):
    w,clock,admin=account_env
    w.import_snapshot(dict(request_id='seed',expected_revision=0,snapshot=site_example()),'local-admin')
    p=w.plan(dict(request_id='plan'),'local-admin');a=p['assignments'][0]
    wid=a['roles'][0]['worker_id'];owner=w.create_account(dict(**credentials('owner'),worker_id=wid),actor=admin['id'])
    payload=dict(request_id='online',proposal_id=p['proposal_id'],proposal_version=1,task_id=a['task_id'],kind='WORKER',person_id=wid,mode='SELF',decision='DECLINE',valid_until=p['expires_at'])
    clock[0]+=timedelta(minutes=31)
    assert not w.caregiver_state(owner['id'])['pending_confirmations']
    with pytest.raises(WorkflowError):w.confirm(payload,owner['id'])
    clock[0]-=timedelta(minutes=31)
    assert w.confirm(payload,owner['id'])['decision']=='DECLINE'
    assert not w.caregiver_state(owner['id'])['pending_confirmations']
    with pytest.raises(WorkflowError):w.commit(dict(commit_key='declined',proposal_id=p['proposal_id'],proposal_version=1),admin['id'])


@pytest.mark.parametrize('reply_timing', ['before_recalculation', 'from_open_old_tab'])
def test_recalculation_shares_one_worker_invitation_and_keeps_reply(account_env, reply_timing):
    w, clock, admin = account_env
    snapshot = site_example()
    snapshot['tasks'] = snapshot['tasks'][:1]
    w.import_snapshot(dict(request_id='seed', expected_revision=0, snapshot=snapshot), 'local-admin')
    first = w.plan(dict(request_id='first', backend='CP_SAT'), 'local-admin')
    assignment, = first['assignments']
    worker_id = assignment['roles'][0]['worker_id']
    caregiver = w.create_account(dict(**credentials('owner'), worker_id=worker_id), actor=admin['id'])
    reply = dict(request_id='online', proposal_id=first['proposal_id'], proposal_version=1,
                 task_id=assignment['task_id'], kind='WORKER', person_id=worker_id,
                 mode='SELF', decision='ACCEPT', valid_until=first['expires_at'])
    if reply_timing == 'before_recalculation':
        original = w.confirm(reply, caregiver['id'])
    clock[0] += timedelta(minutes=1)
    second = w.plan(dict(request_id='second'), 'local-admin')
    invitation, = w.caregiver_state(caregiver['id'])['pending_confirmations']
    assert invitation['proposal_id'] == second['proposal_id']
    if reply_timing == 'from_open_old_tab':
        assert invitation['decision'] == 'UNKNOWN'
        original = w.confirm(reply, caregiver['id'])
    invitation, = w.caregiver_state(caregiver['id'])['pending_confirmations']
    assert invitation['decision'] == 'ACCEPT'
    assert invitation['reply_valid_until'] == first['expires_at'] != second['expires_at']
    assert w.inspect('local-admin')['proposals'][-1]['reused_worker_confirmations'] == [original]

    w.confirm(dict(reply, request_id='elder', proposal_id=second['proposal_id'], kind='ELDER',
                   person_id='E1', evidence_ref='ELDER-TEST'), 'local-admin')
    w._process_confirmation_jobs()
    state = w.inspect('local-admin')
    assert len(state['confirmations']) == 2
    committed, = state['assignments']
    assert committed['proposal_id'] == second['proposal_id']
    assert state['proposals'][-1]['reused_worker_confirmations'] == [original]
    assert not w.caregiver_state(caregiver['id'])['pending_confirmations']


@pytest.mark.parametrize('change', ['time', 'expired', 'unrelated_revision'])
def test_worker_reply_reuse_requires_same_invitation_and_validity(account_env, change):
    w, clock, admin = account_env
    snapshot = site_example()
    snapshot['tasks'] = snapshot['tasks'][:1]
    w.import_snapshot(dict(request_id='seed', expected_revision=0, snapshot=snapshot), 'local-admin')
    first = w.plan(dict(request_id='first'), 'local-admin')
    assignment, = first['assignments']
    worker_id = assignment['roles'][0]['worker_id']
    caregiver = w.create_account(dict(**credentials('owner'), worker_id=worker_id), actor=admin['id'])
    w.confirm(dict(request_id='online', proposal_id=first['proposal_id'], proposal_version=1,
                   task_id=assignment['task_id'], kind='WORKER', person_id=worker_id, mode='SELF',
                   decision='ACCEPT', valid_until=first['expires_at']), caregiver['id'])
    if change == 'time':
        window = snapshot['tasks'][0]['fit_input']['task']['time_window']
        for field in ('start', 'end'):
            window[field] = (timestamp(window[field]) + timedelta(hours=1)).isoformat()
    if change in ('time', 'unrelated_revision'):
        w.import_snapshot(dict(request_id='update', expected_revision=1, snapshot=snapshot), 'local-admin')
    else:
        clock[0] += timedelta(minutes=31)
    w.plan(dict(request_id='second'), 'local-admin')
    invitation, = w.caregiver_state(caregiver['id'])['pending_confirmations']
    assert invitation['decision'] == ('ACCEPT' if change == 'unrelated_revision' else 'UNKNOWN')


def test_new_profile_owned_and_history_protected(account_env):
    w,_,_=account_env
    a=w.create_account(credentials('alice'));b=w.create_account(credentials('bob'))
    data=worker_data();data['availability']=[]
    saved=w.submit_intake(dict(request_id='own',data=data),a['id'],'WORKER')
    assert saved['entity_id']==a['worker_id']
    assert w.inspect(a['id'])['intake']==[saved]
    assert w.inspect(b['id'])['intake']==[]
    with pytest.raises(WorkflowError,match='本人'):w.profile_history(saved['submission_id'],b['id'])
    with pytest.raises(WorkflowError,match='本人'):
        w.submit_intake(dict(request_id='steal',data=data,submission_id=saved['submission_id'],expected_version=1),b['id'],'WORKER')
    with pytest.raises(InputError,match='已有个人档案'):w.submit_intake(dict(request_id='duplicate',data=data),a['id'],'WORKER')
    assert len(w.profile_history(saved['submission_id'],a['id']))==1


def test_binding_and_schedule_executor_supervisor_isolation(account_env):
    w,_,admin=account_env
    w.import_snapshot(dict(request_id='seed',expected_revision=0,snapshot=site_example()),'local-admin')
    plan=w.plan(dict(request_id='plan'),'local-admin');accept(w,plan)
    result=w.commit(dict(commit_key='commit',proposal_id=plan['proposal_id'],proposal_version=1),'local-admin')
    for wid in ('LI','WU','ZHAO'):
        a=w.create_account(dict(**credentials('worker-'+wid.lower()),worker_id=wid),actor=admin['id'])
        expected=[x for x in result['assignments'] if any(r['worker_id']==wid for r in x['roles']) or any(s['supervisor_id']==wid for s in x['supervision'])]
        personal=w.inspect(a['id'])
        assert {x['assignment_id'] for x in personal['assignments']}=={x['assignment_id'] for x in expected}
        assert not set(personal)&{'snapshot','proposals','outbox','confirmations'}
        with pytest.raises(WorkflowError):w.plan(dict(request_id='forbidden'),a['id'])
    with pytest.raises(WorkflowError):w.create_account(dict(**credentials('duplicate'),worker_id='WU'),actor=admin['id'])
    with pytest.raises(WorkflowError):w.create_account(dict(**credentials('steal'),worker_id='LI'))


def test_sessions_hashing_expiry_logout_and_restart(account_env):
    w,clock,_=account_env;a=w.create_account(credentials('alice'))
    token,logged=w.login(credentials('alice'));assert logged==a
    restarted=Workflow(w.path,clock=lambda:clock[0])
    assert restarted.session_account(token)==a
    with w.connect() as db:
        assert db.execute('SELECT password FROM accounts WHERE id=?',(a['id'],)).fetchone()[0]!=credentials('alice')['password']
        assert db.execute('SELECT token_hash FROM account_sessions').fetchone()[0]!=token
    w.logout(token);assert not w.session_account(token)
    token,_=w.login(credentials('alice'));clock[0]+=timedelta(hours=13)
    assert not w.session_account(token)
    with pytest.raises(WorkflowError):w.create_account(credentials('manager2'),'ADMIN')
    for _ in range(10):
        with pytest.raises(WorkflowError):w.login(dict(username='alice',password='wrong'))
    with pytest.raises(WorkflowError) as e:w.login(credentials('alice'))
    assert e.value.status==429


def test_certificate_access_is_scoped_to_owner(account_env):
    w,_,_=account_env
    a=w.create_account(credentials('alice'));b=w.create_account(credentials('bob'))
    content='iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII='
    photo=w.upload_certificate(dict(request_id='photo',name='certificate.png',content=content),a['id'])
    assert w.certificate(photo['id'],a['id'])[0]==base64.b64decode(content)
    assert w.certificate(photo['id'],b['id']) is None
    data=worker_data();data.update(availability=[],certificate_photos=[photo])
    with pytest.raises(InputError,match='其他人员'):
        w.submit_intake(dict(request_id='stolen-photo',data=data),b['id'],'WORKER')
    saved=w.submit_intake(dict(request_id='save-photo',data=data),a['id'],'WORKER')
    assert w.profile_history(saved['submission_id'],a['id'])[0]['data']['certificate_photos']==[photo]


def test_http_auth_no_client_role_or_id_override(account_env):
    w,_,_=account_env
    server=ThreadingHTTPServer(('127.0.0.1',0),handler(w.runs,w))
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    base=f'http://127.0.0.1:{server.server_port}'
    def request(path,data=None,cookie=None,**headers):
        headers.update({'Content-Type':'application/json'})
        if cookie:headers['Cookie']=cookie
        return urlopen(Request(base+path,data=json.dumps(data).encode() if data is not None else None,headers=headers),timeout=10)
    try:
        assert json.load(request('/system/state'))['revision']==0
        assert request('/workflow/admin').status==200
        assert request('/workflow/admin/login').geturl()==base+'/workflow/admin'
        assert request('/workflow/caregiver').geturl()==base+'/workflow/login'
        with pytest.raises(HTTPError) as e:request('/caregiver/state')
        assert e.value.code==401
        with request('/auth/register',dict(**credentials('alice'),role='ADMIN',actor='local-admin')) as response:
            cookie=response.headers['Set-Cookie'].split(';')[0]
            assert 'HttpOnly' in response.headers['Set-Cookie']
            assert json.load(response)['account']['role']=='CAREGIVER'
        # A caregiver session does not block entering the shared management area.
        assert json.load(request('/system/state',cookie=cookie))['revision']==0
        assert request('/system/example',cookie=cookie).status==200
        assert request('/workflow/admin',cookie=cookie).status==200
        with pytest.raises(HTTPError) as e:request('/caregiver/confirm',dict(request_id='bad'))
        assert e.value.code==401
        with pytest.raises(HTTPError) as e:request('/schedule/confirm',dict(kind='WORKER',evidence_ref='forged'))
        assert e.value.code==403
        assert json.load(request('/caregiver/state',cookie=cookie))['assignments']==[]
        assert json.load(request('/public/state',cookie=cookie))['intake']==[]
        with pytest.raises(HTTPError) as e:request('/caregiver/state',cookie=cookie,Origin='https://evil.invalid')
        assert e.value.code==403
        request('/auth/logout',{},cookie).close()
        with pytest.raises(HTTPError) as e:request('/caregiver/state',cookie=cookie)
        assert e.value.code==401
    finally:server.shutdown();server.server_close();thread.join()


def test_management_without_admin_account_and_caregiver_session(tmp_path):
    w=Workflow(tmp_path/'shared-management.db',automatic_travel=False)
    server=ThreadingHTTPServer(('127.0.0.1',0),handler(w.runs,w))
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    base=f'http://127.0.0.1:{server.server_port}'
    def request(path,data=None,cookie=None,portal=None,**headers):
        headers['Content-Type']='application/json'
        if cookie:headers['Cookie']=cookie
        if portal:headers['X-Workbench-Portal']=portal
        return urlopen(Request(base+path,data=json.dumps(data).encode() if data is not None else None,headers=headers),timeout=10)
    try:
        assert json.load(request('/auth/session'))['admin_initialized'] is False
        assert request('/workflow/admin/settings').status==200
        request('/system/snapshot',dict(request_id='seed',expected_revision=0,snapshot=site_example())).close()
        with request('/auth/create-caregiver',dict(**credentials('owner'),worker_id='LI')) as response:
            owner=json.load(response)
        with request('/auth/login',credentials('owner')) as response:
            cookie=response.headers['Set-Cookie'].split(';')[0]
        data=worker_data();data['availability']=[]
        saved=json.load(request('/intake/workers',dict(request_id='profile',data=data),cookie,'caregiver'))
        assert saved['entity_id']==owner['worker_id']
        request('/auth/create-caregiver',dict(**credentials('second'),worker_id='WU'),cookie,'admin').close()
        assert json.load(request('/system/state',cookie=cookie))['snapshot']['workers']
        assert json.load(request('/caregiver/state',cookie=cookie))['account']==owner
        history='/intake/history/'+saved['submission_id']
        assert json.load(request(history,cookie=cookie,portal='admin'))
        with request('/auth/register',credentials('stranger')) as response:
            stranger=response.headers['Set-Cookie'].split(';')[0]
        with pytest.raises(HTTPError) as e:request(history,cookie=stranger,portal='caregiver')
        assert e.value.code==403
        assert json.load(request(history,cookie=stranger,portal='admin'))
        request('/auth/logout',{},cookie).close()
        with pytest.raises(HTTPError) as e:request('/intake/workers',dict(request_id='expired',data=data),cookie,'caregiver')
        assert e.value.code==401
        assert request('/system/state',cookie=cookie).status==200
        with pytest.raises(HTTPError) as e:request('/system/state',Origin='https://evil.invalid')
        assert e.value.code==403
        with pytest.raises(HTTPError) as e:request('/system/state',Host='evil.invalid')
        assert e.value.code==403
        with w.connect() as db:
            assert not db.execute("SELECT 1 FROM accounts WHERE role='ADMIN'").fetchone()
            assert db.execute("SELECT 1 FROM workflow_audit WHERE actor='local-admin'").fetchone()
    finally:server.shutdown();server.server_close();thread.join()
